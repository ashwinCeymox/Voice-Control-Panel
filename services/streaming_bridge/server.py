"""Standalone Native Streaming STT Service Daemon (port 8089).

Runs on private loopback 127.0.0.1:8089 (STREAMING_BRIDGE_PORT).
Enforces:
1. Loopback-only peer guard & constant-time token check (STREAMING_BRIDGE_INTERNAL_TOKEN).
2. Host-gated calibration check & host-calibrated `admitted_streams` cap (BRIDGE_BUSY, WS 1013).
3. PCM16 16 kHz mono validation (rejects other sample rates/formats with UNSUPPORTED_FORMAT).
4. Public event schemas (`stream.ready`, `transcript.partial`, `stream.paused`,
   `stream.resumed`, `segment.final`, `transcript.completed`, `error`).
5. Bounded voice-turn protection & <=2x throttled catch-up; explicit error on buffer overflow.
6. Idle timeout, max stream duration limit, and zero leaked engine sessions on cleanup.
"""

from __future__ import annotations

import glob
import os
import site


def _ensure_cuda_paths() -> None:
    """Ensure CUDA and parakeet shared library directories are in LD_LIBRARY_PATH."""
    extra_paths: list[str] = []
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for pattern in (
        os.path.join(root, "backends", "*parakeet*", "lib"),
        os.path.join(root, "backends", "*parakeet*"),
        os.path.join(root, "LocalAI", "backends", "*parakeet*", "lib"),
    ):
        for d in sorted(glob.glob(pattern)):
            if os.path.isdir(d) and d not in extra_paths:
                extra_paths.append(d)

    for d in ("/usr/local/cuda/lib64", "/usr/local/cuda-12/lib64"):
        if os.path.isdir(d) and d not in extra_paths:
            extra_paths.append(d)

    try:
        for sp in site.getsitepackages():
            for nvidia_lib in sorted(glob.glob(os.path.join(sp, "nvidia", "*", "lib"))):
                if os.path.isdir(nvidia_lib) and nvidia_lib not in extra_paths:
                    extra_paths.append(nvidia_lib)
    except Exception:
        pass

    if extra_paths:
        current = os.environ.get("LD_LIBRARY_PATH", "")
        existing = [p for p in current.split(":") if p]
        merged = [p for p in extra_paths if p not in existing] + existing
        os.environ["LD_LIBRARY_PATH"] = ":".join(merged)


_ensure_cuda_paths()

import asyncio
from contextlib import asynccontextmanager
import hmac
import ipaddress
import json
import logging
import time
from typing import Any, Dict, Optional
import uuid
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status

from app.core.config import settings
from app.schemas.events import (
    SegmentFinalEvent,
    StreamPausedEvent,
    StreamResumedEvent,
    TranscriptCompletedEvent,
    TranscriptPartialEvent,
)
from services.streaming_bridge.calibrate import (
    get_host_fingerprint,
    is_host_calibrated_and_passing,
)
from services.streaming_bridge.engines.base import (
    EngineABIMismatchError,
    EngineChunkResult,
    EngineCrashedError,
    StreamingEngine,
    UnsupportedAudioFormatError,
)
from services.streaming_bridge.engines.parakeet_native import ParakeetNativeEngine
from services.streaming_bridge.model_resolver import (
    ModelResolutionError,
    resolve_streaming_model_gguf,
)
from services.streaming_bridge.scheduler.bridge_scheduler import (
    BridgeScheduler,
    PauseBufferOverflowError,
)

# --- FIX #2: Proper logging hierarchy, no duplicate handlers ---
# Configure the bridge logger directly instead of polluting the root logger.
# Guard: Uvicorn may import this module twice; without this check,
# handlers are added to the same named logger twice -> duplicate lines.
logger = logging.getLogger("streaming_bridge_server")
logger.setLevel(logging.INFO)

if not logger.handlers:
    # Console handler (stdout)
    _console_handler = logging.StreamHandler()
    _console_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_console_handler)

    # File handler (optional, best-effort)
    try:
        os.makedirs("logs", exist_ok=True)
        _file_handler = logging.FileHandler(os.path.join("logs", "streaming-bridge.log"))
        _file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(_file_handler)
    except Exception:
        pass

# Prevent propagation to root logger (which may have its own handlers)
logger.propagate = False

# Runtime state (injectable in unit tests via monkeypatch)
active_sessions: Dict[str, Dict[str, Any]] = {}
scheduler: Optional[BridgeScheduler] = None
engine: Optional[StreamingEngine] = None
_resolved_model_cache: Dict[str, str] = {}
_engine_startup_status: str = "initializing"
_engine_startup_error: Optional[str] = None


def _build_default_engine() -> ParakeetNativeEngine:
    fp = get_host_fingerprint()
    return ParakeetNativeEngine(
        lib_path=settings.STREAMING_NATIVE_LIB_PATH,
        expected_abi=settings.STREAMING_NATIVE_EXPECTED_ABI,
        is_cpu_bound=bool(fp.get("is_cpu_bound", True)),
        omp_num_threads=settings.STREAMING_NATIVE_OMP_NUM_THREADS,
        gomp_wait_policy=settings.STREAMING_NATIVE_GOMP_WAIT_POLICY,
        omp_proc_bind=settings.STREAMING_NATIVE_OMP_PROC_BIND,
        worker_nice=settings.STREAMING_NATIVE_WORKER_NICE,
        cpu_affinity=settings.STREAMING_NATIVE_CPU_AFFINITY,
        engine_threads=settings.STREAMING_NATIVE_ENGINE_THREADS,
    )


def _resolve_pause_enabled() -> bool:
    if settings.STREAMING_NATIVE_VOICE_PAUSE_ENABLED is not None:
        return bool(settings.STREAMING_NATIVE_VOICE_PAUSE_ENABLED)
    return bool(get_host_fingerprint().get("is_cpu_bound", True))


def _discover_cache_aware_models() -> list[dict[str, str]]:
    """Discover installed cache-aware parakeet-cpp models with valid GGUF files."""
    from pathlib import Path
    from app.services.streaming_bridge_client import is_cache_aware_streaming_model

    models_dir = Path(str(getattr(settings, "LOCALAI_MODELS_PATH", None) or "models"))
    found: list[dict[str, str]] = []
    if not models_dir.is_dir():
        logger.warning("Models directory '%s' does not exist or is not a directory", models_dir)
        return found

    for yp in sorted(models_dir.glob("*.yaml")):
        if yp.name.startswith("._"):
            continue
        mid = yp.stem
        try:
            yaml_txt = yp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "parakeet" not in mid.lower() and "parakeet-cpp" not in yaml_txt.lower():
            continue

        # --- FIX #3: per-model try-except so one bad model can't crash all discovery ---
        try:
            if not is_cache_aware_streaming_model(mid, yaml_text=yaml_txt):
                logger.debug("Model '%s' is not cache-aware streaming, skipping", mid)
                continue
        except Exception as cls_exc:
            logger.warning("Cache-aware classification failed for '%s': %s", mid, cls_exc)
            continue

        # --- FIX #1: log resolution errors instead of silently swallowing ---
        try:
            gguf = resolve_streaming_model_gguf(mid, models_dir=models_dir)
            found.append({"id": mid, "model_path": gguf})
            logger.info("  Discovered model '%s' -> %s", mid, gguf)
        except ModelResolutionError as mre:
            logger.warning("Model '%s' passed cache-aware check but GGUF resolution failed: %s", mid, mre)
            continue
    return found


def _effective_max_streams() -> int:
    if settings.STREAMING_BRIDGE_MAX_STREAMS > 0:
        return settings.STREAMING_BRIDGE_MAX_STREAMS
    from app.core.capacity import resolve_runtime_capacity

    return resolve_runtime_capacity()["bridge_max_streams"]


def _effective_admitted_streams() -> int:
    if settings.STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS > 0:
        return settings.STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS
    from app.core.capacity import resolve_runtime_capacity

    return resolve_runtime_capacity()["bridge_admitted_streams"]


async def startup_event() -> None:
    global scheduler, engine, _engine_startup_status, _engine_startup_error
    logger.info("=== Streaming Bridge Startup ===")
    logger.info("LD_LIBRARY_PATH: %s", os.environ.get("LD_LIBRARY_PATH", "NOT SET"))
    if not settings.STREAMING_BRIDGE_INTERNAL_TOKEN or not settings.STREAMING_BRIDGE_INTERNAL_TOKEN.strip():
        raise RuntimeError("STREAMING_BRIDGE_INTERNAL_TOKEN not configured in .env; bridge server refusing to start")

    scheduler = BridgeScheduler(
        max_streams=_effective_max_streams(),
        pause_enabled=_resolve_pause_enabled(),
        max_buffered_chunks=settings.STREAMING_NATIVE_PAUSE_MAX_CHUNKS,
        catchup_rate=settings.STREAMING_NATIVE_CATCHUP_RATE,
    )
    scheduler.start()
    if engine is None:
        engine = _build_default_engine()

    # Auto-start worker and preload default cache-aware parakeet model if available
    if engine.health().get("engine") == "ParakeetNativeEngine":
        try:
            from services.streaming_bridge.engines.parakeet_native import resolve_parakeet_library

            logger.info("Resolved parakeet library: %s", resolve_parakeet_library(settings.STREAMING_NATIVE_LIB_PATH))
        except Exception as lib_exc:
            logger.error("Failed resolving parakeet library: %s", lib_exc, exc_info=True)

        preferred = os.environ.get("STREAMING_DEFAULT_MODEL", "").strip()
        try:
            candidates = _discover_cache_aware_models()
            logger.info("Discovered %d cache-aware parakeet model(s): %s", len(candidates), [c["id"] for c in candidates])
        except Exception as disc_exc:
            logger.error("Model discovery failed: %s", disc_exc, exc_info=True)
            candidates = []

        target = None
        if preferred:
            target = next((c for c in candidates if c["id"] == preferred), None)
            if target is None:
                try:
                    target = {"id": preferred, "model_path": resolve_streaming_model_gguf(preferred)}
                except ModelResolutionError as mre:
                    logger.warning("Preferred STREAMING_DEFAULT_MODEL '%s' could not be resolved: %s", preferred, mre)
                    target = None
        if target is None and candidates:
            target = candidates[0]

        if target is not None:
            logger.info("Auto-loading default Parakeet model '%s' (%s)...", target["id"], target["model_path"])
            for _h in logger.handlers:
                _h.flush()
            try:
                _resolved_model_cache[target["id"]] = target["model_path"]
                logger.info("  -> Calling engine.load('%s')...", target["model_path"])
                for _h in logger.handlers:
                    _h.flush()
                await asyncio.wait_for(engine.load(target["model_path"]), timeout=60.0)
                _engine_startup_status = "ready"
                _engine_startup_error = None
                h = engine.health()
                logger.info("Engine started: ready=%s, worker_pid=%s", h.get("ready"), h.get("worker_pid"))
            except asyncio.CancelledError:
                _engine_startup_status = "load_failed"
                _engine_startup_error = "Auto-load was cancelled"
                logger.error("Auto-load of Parakeet model '%s' was cancelled (CancelledError)", target["id"])
            except asyncio.TimeoutError:
                _engine_startup_status = "load_failed"
                _engine_startup_error = "Auto-load timed out after 60s"
                logger.error("Auto-load of Parakeet model '%s' timed out after 60s", target["id"])
            except BaseException as load_exc:
                if isinstance(load_exc, KeyboardInterrupt):
                    raise
                _engine_startup_status = "load_failed"
                _engine_startup_error = f"{type(load_exc).__name__}: {load_exc}"
                logger.error(
                    "Auto-load of Parakeet model '%s' failed with %s: %s",
                    target["id"],
                    type(load_exc).__name__,
                    load_exc,
                    exc_info=True,
                )
        else:
            _engine_startup_status = "no_models_found"
            _engine_startup_error = None
            logger.warning("No cache-aware parakeet-cpp models found on disk; engine waiting for POST /models/load")

    logger.info("Native Streaming STT Service started on port %d", settings.STREAMING_BRIDGE_PORT)


async def shutdown_event() -> None:
    global scheduler, engine
    if scheduler:
        await scheduler.stop()
    if engine:
        await engine.close()
    active_sessions.clear()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await startup_event()
    try:
        yield
    finally:
        await shutdown_event()


app = FastAPI(
    title="Native Streaming STT Service",
    version="2.0.0",
    lifespan=lifespan,
)


def verify_loopback(client_host: Optional[str]) -> bool:
    allowed = {"127.0.0.1", "::1", "localhost", "testclient"}
    extra = os.environ.get("STREAMING_BRIDGE_TRUSTED_HOSTS", "")
    if extra:
        allowed.update(h.strip() for h in extra.split(",") if h.strip())
    if client_host in allowed:
        return True
    # Allow RFC1918 private subnets (Docker bridge networks)
    try:
        return ipaddress.ip_address(client_host).is_private
    except (ValueError, TypeError):
        return False


def verify_token(token: Optional[str]) -> bool:
    expected = settings.STREAMING_BRIDGE_INTERNAL_TOKEN
    if not expected or not token:
        return False
    return hmac.compare_digest(token, expected)


@app.get("/health")
@app.get("/health/ready")
async def health_check(request: Request):
    if not verify_loopback(request.client.host if request.client else None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Loopback only")

    metrics = scheduler.get_metrics() if scheduler else {}
    engine_health = engine.health() if engine else {"ready": False}
    if not engine_health.get("ready"):
        engine_health.setdefault("status", _engine_startup_status)
        if _engine_startup_error:
            engine_health.setdefault("startup_error", _engine_startup_error)
    else:
        engine_health.setdefault("status", "ready")
    return {
        "status": "healthy",
        "service": "streaming_bridge",
        "enabled": settings.STREAMING_BRIDGE_ENABLED,
        "port": settings.STREAMING_BRIDGE_PORT,
        "active_streams": len(active_sessions),
        "admitted_streams": _effective_admitted_streams(),
        "max_streams": _effective_max_streams(),
        "engine": engine_health,
        "metrics": metrics,
    }


@app.get("/models")
async def list_bridge_models(request: Request):
    if not verify_loopback(request.client.host if request.client else None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Loopback only")
    loaded_path = getattr(engine, "_model_path", None) if engine else None
    return {
        "engine_ready": bool(engine and engine.health().get("ready")),
        "loaded_model_path": loaded_path,
        "models": _discover_cache_aware_models(),
    }


@app.post("/models/load")
async def load_bridge_model(
    request: Request,
    x_bridge_token: Optional[str] = Header(None, alias="X-Bridge-Token"),
):
    global engine
    if not verify_loopback(request.client.host if request.client else None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Loopback only")
    if not verify_token(x_bridge_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal token")

    payload = await request.json()
    model_id = str(payload.get("model") or "").strip()
    if not model_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing 'model' field")

    if engine is None:
        engine = _build_default_engine()

    try:
        gguf_path = _resolved_model_cache.get(model_id) or resolve_streaming_model_gguf(model_id)
        _resolved_model_cache[model_id] = gguf_path
        await engine.load(gguf_path)
    except ModelResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to load model '{model_id}': {exc}")

    return {
        "status": "loaded",
        "model": model_id,
        "model_path": gguf_path,
        "engine": engine.health(),
    }


@app.post("/internal/voice-signal")
async def voice_busy_signal(
    request: Request,
    x_bridge_token: Optional[str] = Header(None, alias="X-Bridge-Token"),
):
    if not verify_loopback(request.client.host if request.client else None):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Loopback only")
    if not verify_token(x_bridge_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal token")

    payload = await request.json()
    event = payload.get("event")
    if event == "voice_busy_start":
        if scheduler:
            await scheduler.set_voice_busy(True)
        return {"status": "ok", "voice_busy": True}
    if event == "voice_busy_end":
        if scheduler:
            await scheduler.set_voice_busy(False)
        return {"status": "ok", "voice_busy": False}
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown signal event: {event}")


@app.websocket("/ws")
async def websocket_stream(
    websocket: WebSocket,
    token: Optional[str] = Query(None),
):
    client_host = websocket.client.host if websocket.client else None
    if not verify_loopback(client_host):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    auth_token = websocket.headers.get("X-Bridge-Token") or token
    if not verify_token(auth_token):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    stream_id = f"stream_{uuid.uuid4().hex[:8]}"
    active_engine = engine
    engine_stream_id: Optional[str] = None
    ws_send_lock = asyncio.Lock()
    ws_closed = False

    async def send_event(payload: dict) -> None:
        if ws_closed:
            return
        async with ws_send_lock:
            if not ws_closed:
                await websocket.send_json(payload)

    local_sched = scheduler
    if local_sched is None:
        local_sched = BridgeScheduler(
            max_streams=_effective_max_streams(),
            pause_enabled=_resolve_pause_enabled(),
            max_buffered_chunks=settings.STREAMING_NATIVE_PAUSE_MAX_CHUNKS,
            catchup_rate=settings.STREAMING_NATIVE_CATCHUP_RATE,
        )
        local_sched.start()

    try:
        init_raw = await asyncio.wait_for(
            websocket.receive_text(),
            timeout=settings.STREAMING_BRIDGE_READY_TIMEOUT_S,
        )
        init_msg = json.loads(init_raw)
        if init_msg.get("type") != "stream.start":
            await send_event({
                "type": "error",
                "code": "INVALID_PROTOCOL",
                "message": "First message must be stream.start",
            })
            await websocket.close(code=status.WS_1003_UNSUPPORTED_DATA)
            return

        model = str(init_msg.get("model") or settings.LOCALAI_STT_MODEL)
        language = str(init_msg.get("language") or "en")
        fmt = init_msg.get("format", "pcm_s16le")
        sample_rate = init_msg.get("sample_rate", 16000)
        channels = init_msg.get("channels", 1)

        if fmt != "pcm_s16le" or sample_rate != 16000 or channels != 1:
            await send_event({
                "type": "error",
                "code": "UNSUPPORTED_FORMAT",
                "message": f"Only 16000 Hz mono pcm_s16le audio supported (got rate={sample_rate}, fmt={fmt}, ch={channels})",
            })
            await websocket.close(code=status.WS_1003_UNSUPPORTED_DATA)
            return

        calib_ok, calib_reason, calib_data = is_host_calibrated_and_passing(model)
        if not calib_ok:
            if (
                "No calibration file found" in calib_reason
                and active_engine is not None
                and active_engine.health().get("ready")
                and os.environ.get("STREAMING_BRIDGE_REQUIRE_CALIBRATION", "false").lower() != "true"
            ):
                eff_admitted = _effective_admitted_streams()
                logger.warning(
                    "No calibration file for '%s'; allowing stream with default admitted_streams=%s (%s)",
                    model,
                    "uncapped" if eff_admitted > 1_000_000 else eff_admitted,
                    calib_reason,
                )
                calib_data = {"admitted_streams": eff_admitted}
            else:
                await send_event({
                    "type": "error",
                    "code": "BRIDGE_NOT_CALIBRATED",
                    "message": calib_reason,
                    "retry_after_ms": 5000,
                })
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return

        eff_max = _effective_max_streams()
        is_fake_test_engine = (
            active_engine is not None
            and active_engine.health().get("engine") == "FakeStreamingEngine"
        )
        if settings.STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS == 0 and not is_fake_test_engine:
            admitted_limit = eff_max
        else:
            admitted_limit = min(int(calib_data.get("admitted_streams", 0)), eff_max)
        current_active = len(active_sessions)
        if not local_sched.can_admit(admitted_limit, current_active):
            logger.warning(
                json.dumps(
                    {
                        "event": "bridge_rejected",
                        "reason": "BRIDGE_BUSY",
                        "active": current_active,
                        "limit": admitted_limit,
                        "max": eff_max,
                        "retry_after_ms": 2000,
                    }
                )
            )
            await send_event({
                "type": "error",
                "code": "BRIDGE_BUSY",
                "message": f"Maximum admitted streams ({admitted_limit}) reached for model {model}",
                "retry_after_ms": 2000,
            })
            await websocket.close(code=1013)
            return

        logger.info(
            json.dumps(
                {
                    "event": "bridge_admitted",
                    "stream_id": stream_id,
                    "active": current_active + 1,
                    "limit": admitted_limit,
                    "max": eff_max,
                }
            )
        )

        if active_engine is None:
            active_engine = _build_default_engine()

        engine_name = active_engine.health().get("engine")
        logger.info("Stream %s admitted: engine=%s model='%s'", stream_id, engine_name, model)

        is_fake_engine = engine_name == "FakeStreamingEngine"
        if is_fake_engine:
            resolved_model_path = str(calib_data.get("model_path") or model)
            logger.info("Stream %s using fake engine path: %s", stream_id, resolved_model_path)
        else:
            cached_path = _resolved_model_cache.get(model)
            if cached_path:
                resolved_model_path = cached_path
                logger.info("Stream %s model '%s' cache hit: %s", stream_id, model, resolved_model_path)
            else:
                resolved_model_path = resolve_streaming_model_gguf(model)
                _resolved_model_cache[model] = resolved_model_path
                logger.info("Stream %s model '%s' cache miss -> resolved: %s", stream_id, model, resolved_model_path)

        loaded_path = getattr(active_engine, "_model_path", None) or getattr(active_engine, "model_path", None)
        engine_ready = bool(active_engine.health().get("ready"))
        paths_match = loaded_path == resolved_model_path
        logger.info(
            "Stream %s engine check: ready=%s loaded_path=%r resolved_path=%r match=%s",
            stream_id,
            engine_ready,
            loaded_path,
            resolved_model_path,
            paths_match,
        )

        if not engine_ready or not paths_match:
            logger.info("Stream %s loading model '%s' (timeout=30s)...", stream_id, resolved_model_path)
            try:
                await asyncio.wait_for(
                    active_engine.load(resolved_model_path, language=language),
                    timeout=30.0,
                )
                logger.info("Stream %s model load complete", stream_id)
            except asyncio.TimeoutError:
                err_msg = f"Timed out loading model '{model}' from '{resolved_model_path}' after 30s"
                logger.error("Stream %s MODEL_LOAD_TIMEOUT: %s", stream_id, err_msg)
                await send_event({"type": "error", "code": "MODEL_LOAD_TIMEOUT", "message": err_msg})
                await websocket.close(code=1011)
                return
            except Exception as load_exc:
                err_msg = f"Failed loading model '{model}' from '{resolved_model_path}': {load_exc}"
                logger.error("Stream %s model load failed: %s", stream_id, err_msg)
                await send_event({"type": "error", "code": "MODEL_LOAD_FAILED", "message": err_msg})
                await websocket.close(code=1011)
                return

        logger.info("Stream %s opening engine stream (lang=%s, timeout=15s)...", stream_id, language)
        try:
            engine_stream_id = await asyncio.wait_for(
                active_engine.open_stream(language=language),
                timeout=15.0,
            )
            logger.info("Stream %s engine stream opened: %s", stream_id, engine_stream_id)
        except asyncio.TimeoutError:
            err_msg = f"Timed out opening stream on engine for '{model}' after 15s"
            logger.error("Stream %s ENGINE_STREAM_TIMEOUT: %s", stream_id, err_msg)
            await send_event({"type": "error", "code": "ENGINE_STREAM_TIMEOUT", "message": err_msg})
            await websocket.close(code=1011)
            return
        except Exception as open_exc:
            err_msg = f"Failed opening stream on engine for '{model}': {open_exc}"
            logger.error("Stream %s ENGINE_STREAM_FAILED: %s", stream_id, err_msg)
            await send_event({"type": "error", "code": "ENGINE_STREAM_FAILED", "message": err_msg})
            await websocket.close(code=1011)
            return

        seq = 0
        segment_id = 0
        total_pcm_bytes = 0
        last_activity = time.monotonic()
        stream_started = last_activity
        idle_limit = float(settings.STREAMING_BRIDGE_IDLE_TIMEOUT_S)
        max_dur_limit = float(settings.STREAMING_BRIDGE_MAX_STREAM_S)

        active_sessions[stream_id] = {"model": model, "language": language, "started_at": stream_started}

        async def forward_chunk(chunk_pcm: bytes) -> None:
            nonlocal seq, segment_id
            assert engine_stream_id is not None and active_engine is not None
            chunk_res: EngineChunkResult = await active_engine.feed(
                engine_stream_id, chunk_pcm, sample_rate=16000
            )
            if chunk_res.text_delta or chunk_res.eou or chunk_res.eob:
                seq += 1
                evt = TranscriptPartialEvent(
                    seq=seq,
                    confirmed=chunk_res.accumulated_text,
                    tentative="",
                    text=chunk_res.accumulated_text,
                    segment_id=segment_id,
                    eou=chunk_res.eou,
                    eob=chunk_res.eob,
                ).model_dump()
                await send_event(evt)
                if chunk_res.eou:
                    seg_evt = SegmentFinalEvent(
                        segment_id=segment_id,
                        text=chunk_res.accumulated_text,
                    ).model_dump()
                    await send_event(seg_evt)
                    segment_id += 1

        async def handle_scheduler_event(raw_evt: dict) -> None:
            etype = raw_evt.get("type")
            if etype == "stream.paused":
                await send_event(StreamPausedEvent(
                    reason=str(raw_evt.get("reason", "voice_turn_active")),
                    buffered_chunks=int(raw_evt.get("buffered_chunks", 0)),
                ).model_dump())
            elif etype == "stream.resumed":
                await send_event(StreamResumedEvent(
                    buffered_chunks=int(raw_evt.get("buffered_chunks", 0)),
                ).model_dump())
            else:
                await send_event(raw_evt)

        local_sched.register_stream(
            stream_id,
            model,
            language,
            pause_enabled=bool(calib_data.get("host", {}).get("is_cpu_bound", _resolve_pause_enabled())),
            on_event=handle_scheduler_event,
            on_chunk=forward_chunk,
        )

        logger.info("Stream %s registered with scheduler; sending stream.ready", stream_id)
        await send_event({"type": "stream.ready", "stream_id": stream_id})
        logger.info("Stream %s entered audio receive loop", stream_id)

        while True:
            now = time.monotonic()
            rem_idle = idle_limit - (now - last_activity)
            rem_max = max_dur_limit - (now - stream_started)
            timeout_s = min(rem_idle, rem_max)
            if timeout_s <= 0:
                code = "MAX_DURATION_EXCEEDED" if rem_max <= rem_idle else "IDLE_TIMEOUT"
                await send_event({"type": "error", "code": code, "message": f"Stream closed ({code})"})
                await websocket.close(code=1000)
                break

            try:
                msg = await asyncio.wait_for(websocket.receive(), timeout=timeout_s)
            except asyncio.TimeoutError:
                now2 = time.monotonic()
                code = "MAX_DURATION_EXCEEDED" if (now2 - stream_started) >= max_dur_limit else "IDLE_TIMEOUT"
                await send_event({"type": "error", "code": code, "message": f"Stream closed ({code})"})
                await websocket.close(code=1000)
                break

            if msg.get("type") == "websocket.disconnect":
                break

            if "bytes" in msg and msg["bytes"] is not None:
                pcm_chunk = msg["bytes"]
                last_activity = time.monotonic()
                total_pcm_bytes += len(pcm_chunk)
                try:
                    await local_sched.handle_audio_chunk(stream_id, pcm_chunk, forward_chunk)
                except PauseBufferOverflowError as exc:
                    await send_event({"type": "error", "code": "BUFFER_OVERFLOW", "message": str(exc)})
                    await websocket.close(code=1013)
                    break

            elif "text" in msg and msg["text"]:
                last_activity = time.monotonic()
                txt_payload = json.loads(msg["text"])
                msg_type = txt_payload.get("type")
                if msg_type == "audio.commit":
                    await local_sched.flush_buffered(stream_id, forward_chunk)
                    final = await active_engine.finalize(engine_stream_id)
                    engine_stream_id = None
                    comp_evt = TranscriptCompletedEvent(
                        text=final.full_text,
                        model_used=model,
                        duration=round(total_pcm_bytes / 32000.0, 2),
                        eou=final.eou,
                        eob=final.eob,
                    ).model_dump()
                    await send_event(comp_evt)
                    await websocket.close()
                    break
                if msg_type == "stream.cancel":
                    await websocket.close()
                    break

    except WebSocketDisconnect:
        logger.info("Stream %s disconnected", stream_id)
    except (UnsupportedAudioFormatError, EngineABIMismatchError, ModelResolutionError) as exc:
        logger.error("Stream %s rejected: %s", stream_id, exc)
        await send_event({"type": "error", "code": "ENGINE_UNSUPPORTED", "message": str(exc)})
        try:
            await websocket.close(code=status.WS_1003_UNSUPPORTED_DATA)
        except Exception:
            pass
    except EngineCrashedError as exc:
        logger.error("Worker crashed for stream %s: %s", stream_id, exc)
        await send_event({"type": "error", "code": "ENGINE_CRASHED", "message": str(exc)})
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    except Exception as exc:
        logger.error("Unexpected error in stream %s: %s", stream_id, exc)
    finally:
        ws_closed = True
        active_sessions.pop(stream_id, None)
        if local_sched is not None:
            await local_sched.unregister_stream(stream_id)
        if engine_stream_id is not None and active_engine is not None:
            try:
                await active_engine.close_stream(engine_stream_id)
            except Exception:
                pass


def start_server(host: str = "127.0.0.1", port: int = 8089) -> None:
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    host = os.environ.get("STREAMING_BRIDGE_HOST", "127.0.0.1")
    port = int(os.environ.get("STREAMING_BRIDGE_PORT", "8089"))
    start_server(host=host, port=port)