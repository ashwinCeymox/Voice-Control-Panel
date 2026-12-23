"""local-tts provider client adhering to saghul/local-tts contracts."""

import asyncio
import base64
import json
import logging
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
import httpx
import websockets
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK
from app.core.config import settings
from app.core.errors import ProviderTimeoutError, ProviderUnavailableError
from app.schemas.voice import Voice, VoiceSettings

logger = logging.getLogger("voice_agent.providers.tts")

# Per-engine concurrency gates to allow fast engines (e.g. kokoro) higher parallelism
# while serializing heavier/unknown engines by default.
_tts_gates: Dict[str, asyncio.Semaphore] = {}
_tts_gates_lock = asyncio.Lock()

TTS_ENGINE_CONCURRENCY: Dict[str, int] = {}

_ENGINE_VOICES_TTL_S: float = 300.0
_engine_voices_cache: Dict[str, Tuple[List[str], float]] = {}
_engine_voices_lock: Optional[asyncio.Lock] = None
_engine_voices_lock_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_engine_voices_lock() -> asyncio.Lock:
    global _engine_voices_lock, _engine_voices_lock_loop
    loop = asyncio.get_running_loop()
    if _engine_voices_lock is None or _engine_voices_lock_loop is not loop:
        _engine_voices_lock = asyncio.Lock()
        _engine_voices_lock_loop = loop
    return _engine_voices_lock


async def get_tts_gate(model_id: str) -> asyncio.Semaphore:
    key = (model_id or settings.LOCAL_TTS_MODEL or "kokoro").strip().lower()
    async with _tts_gates_lock:
        if key not in _tts_gates:
            cap = TTS_ENGINE_CONCURRENCY.get(key, TTS_ENGINE_CONCURRENCY.get("default", 1000))
            _tts_gates[key] = asyncio.Semaphore(cap)
        return _tts_gates[key]


class LocalTTSClient:
    _cached_voices: List[Voice] = []

    def __init__(
        self,
        http_base_url: Optional[str] = None,
        ws_base_url: Optional[str] = None,
    ):
        self.http_base_url = (http_base_url or settings.LOCAL_TTS_HTTP_BASE_URL).rstrip(
            "/"
        )
        self.ws_base_url = (ws_base_url or settings.LOCAL_TTS_WS_BASE_URL).rstrip("/")

    async def _fetch_engine_voices(self, model_id: str, engine_key: str) -> Optional[List[str]]:
        """Fetch and cache the voice list for a non-Kokoro engine."""
        url = f"{self.http_base_url}/v1/voices?model_id={model_id}"
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    payload = resp.json()
                    raw_voices = (
                        payload
                        if isinstance(payload, list)
                        else payload.get("voices", [])
                    )
                    parsed: List[str] = []
                    for v in raw_voices:
                        if isinstance(v, str) and v.strip():
                            parsed.append(v.strip())
                        elif isinstance(v, dict):
                            vid = v.get("voice_id") or v.get("id")
                            if vid:
                                parsed.append(str(vid))
                    _engine_voices_cache[engine_key] = (parsed, time.monotonic())
                    return parsed
        except Exception as exc:
            logger.debug(
                "Voice lookup failed for engine '%s' (%s)",
                model_id,
                exc,
            )
        return None

    async def _resolve_voice(self, voice_id: str, model_id: Optional[str]) -> Tuple[str, Optional[str]]:
        """Validate voice_id for non-Kokoro engines and fall back to the engine's first voice if invalid.

        Returns (resolved_voice, fallback_voice_or_none).
        """
        if not model_id:
            return voice_id, None
        engine_key = model_id.strip().lower()
        if engine_key in ("kokoro", "kokoro-82m", "default") or engine_key.startswith("loadtts:"):
            return voice_id, None

        now = time.monotonic()
        cached = _engine_voices_cache.get(engine_key)
        voices: Optional[List[str]] = None
        used_cache = False
        if cached is not None and (now - cached[1]) < _ENGINE_VOICES_TTL_S:
            voices = cached[0]
            used_cache = True
        else:
            async with _get_engine_voices_lock():
                now = time.monotonic()
                cached = _engine_voices_cache.get(engine_key)
                if cached is not None and (now - cached[1]) < _ENGINE_VOICES_TTL_S:
                    voices = cached[0]
                    used_cache = True
                else:
                    voices = await self._fetch_engine_voices(model_id, engine_key)
                    if voices is None:
                        return voice_id, None

        if voices is None:
            return voice_id, None
        if voice_id in voices:
            return voice_id, None

        # On cache hit miss, bypass TTL once and refresh before deciding it's unknown
        if used_cache:
            async with _get_engine_voices_lock():
                refreshed = await self._fetch_engine_voices(model_id, engine_key)
                if refreshed is not None:
                    voices = refreshed
            if voice_id in voices:
                return voice_id, None

        if not voices:
            logger.warning(
                "Voice '%s' not available for engine '%s', using fallback 'default'",
                voice_id,
                model_id,
            )
            return "default", "default"

        fallback_voice = voices[0]
        logger.warning(
            "Voice '%s' not available for engine '%s', using fallback '%s'",
            voice_id,
            model_id,
            fallback_voice,
        )
        return fallback_voice, fallback_voice

    async def synthesize_http(
        self,
        text: str,
        voice_id: Optional[str] = None,
        model_id: Optional[str] = None,
        speed: float = 1.0,
        language: Optional[str] = None,
        deterministic: bool = False,
        _gate_already_held: bool = False,
    ) -> bytes:
        """One-shot HTTP speech synthesis returning raw PCM (24kHz, 16-bit signed mono)."""
        pcm_bytes, _ = await self.synthesize_http_with_meta(
            text=text,
            voice_id=voice_id,
            model_id=model_id,
            speed=speed,
            language=language,
            deterministic=deterministic,
            _gate_already_held=_gate_already_held,
        )
        return pcm_bytes

    async def synthesize_http_with_meta(
        self,
        text: str,
        voice_id: Optional[str] = None,
        model_id: Optional[str] = None,
        speed: float = 1.0,
        language: Optional[str] = None,
        deterministic: bool = False,
        _gate_already_held: bool = False,
    ) -> Tuple[bytes, Optional[str]]:
        """One-shot HTTP speech synthesis returning (raw_pcm, fallback_voice_or_none)."""
        if _gate_already_held:
            return await self._do_synthesize_http(
                text=text,
                voice_id=voice_id,
                model_id=model_id,
                speed=speed,
                language=language,
                deterministic=deterministic,
            )
        target_model = model_id or settings.LOCAL_TTS_MODEL
        gate = await get_tts_gate(target_model)
        async with gate:
            return await self._do_synthesize_http(
                text=text,
                voice_id=voice_id,
                model_id=model_id,
                speed=speed,
                language=language,
                deterministic=deterministic,
            )

    async def _do_synthesize_http(
        self,
        text: str,
        voice_id: Optional[str] = None,
        model_id: Optional[str] = None,
        speed: float = 1.0,
        language: Optional[str] = None,
        deterministic: bool = False,
    ) -> Tuple[bytes, Optional[str]]:
        target_voice = voice_id or settings.LOCAL_TTS_VOICE_ID
        target_model = model_id or settings.LOCAL_TTS_MODEL

        # Route load-tts models to their own port (OpenAI-compatible API)
        if target_model and target_model.lower().startswith("loadtts:"):
            pcm = await self._synthesize_loadtts(
                text=text,
                model_id=target_model,
                voice_id=target_voice,
                speed=speed,
                language=language,
                deterministic=deterministic,
            )
            return pcm, None

        target_voice, fallback_voice = await self._resolve_voice(target_voice, target_model)

        url = f"{self.http_base_url}/v1/text-to-speech/{target_voice}/stream"

        payload: Dict[str, object] = {
            "text": text,
            "model_id": target_model,
            "voice_settings": {"speed": speed},
        }
        if language and language.strip():
            payload["language"] = language.strip()

        try:
            # 120s read timeout allows initial Hugging Face Kokoro-82M weight download on first synthesis
            timeout_cfg = httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=15.0)
            async with httpx.AsyncClient(timeout=timeout_cfg) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    return resp.content, fallback_voice
                elif resp.status_code == 404:
                    # Fallback for OpenAI-compatible Kokoro server (e.g. Kokoro-FastAPI / kokoro-onnx on Linux)
                    openai_url = f"{self.http_base_url}/v1/audio/speech"
                    openai_payload = {
                        "model": target_model,
                        "input": text,
                        "voice": target_voice,
                        "speed": speed,
                        "response_format": "pcm",
                    }
                    oa_resp = await client.post(openai_url, json=openai_payload)
                    if oa_resp.status_code == 200:
                        return oa_resp.content, fallback_voice
                    logger.error(
                        "local-tts OpenAI fallback error %d: %s",
                        oa_resp.status_code,
                        oa_resp.text,
                    )
                    raise ProviderUnavailableError("local-tts", details=oa_resp.text)
                else:
                    logger.error(
                        "local-tts HTTP error %d: %s", resp.status_code, resp.text
                    )
                    raise ProviderUnavailableError("local-tts", details=resp.text)
        except httpx.TimeoutException:
            raise ProviderTimeoutError("local-tts")
        except httpx.RequestError as exc:
            err_msg = str(exc)
            if "incomplete chunked read" in err_msg or "peer closed connection" in err_msg:
                err_msg = (
                    f"{err_msg}. Kokoro synthesis aborted by engine. "
                    "On Linux, Kokoro requires 'espeak-ng' ('apt-get install -y espeak-ng') "
                    "and model weights in ~/.cache/huggingface. Check logs/local-tts.log for the engine traceback."
                )
            raise ProviderUnavailableError("local-tts", details=err_msg)

    def _resolve_loadtts_port(self, model_id: str) -> int:
        """Resolve the running port for a loadtts:<name> model from models/tts/registry.json."""
        import json as _json
        from pathlib import Path as _Path

        model_name = model_id.split(":", 1)[1] if ":" in model_id else model_id
        registry_path = _Path("models/tts/registry.json")
        if not registry_path.is_file():
            raise ProviderUnavailableError("load-tts", details="registry.json not found")

        reg = _json.loads(registry_path.read_text(encoding="utf-8"))
        entry = reg.get(model_name) or next(
            (v for k, v in reg.items() if k.lower() == model_name.lower()), None
        )
        if not entry or entry.get("status") != "running" or not entry.get("port"):
            raise ProviderUnavailableError(
                "load-tts", details=f"Model '{model_name}' is not running"
            )
        return int(entry["port"])

    @staticmethod
    def _extract_error_detail(resp: httpx.Response, raw_body: Optional[bytes] = None) -> str:
        text = raw_body.decode("utf-8", errors="replace") if raw_body is not None else resp.text
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "detail" in data:
                return str(data["detail"])
        except Exception:
            pass
        return text or f"HTTP {resp.status_code}"

    async def _synthesize_loadtts(
        self,
        text: str,
        model_id: str,
        voice_id: str = "default",
        speed: float = 1.0,
        language: Optional[str] = None,
        deterministic: bool = False,
    ) -> bytes:
        """Synthesize via a load-tts model running on its own port."""
        from fastapi import HTTPException

        port = self._resolve_loadtts_port(model_id)
        url = f"http://127.0.0.1:{port}/v1/audio/speech"
        payload: Dict[str, object] = {
            "input": text,
            "voice": voice_id or "default",
            "speed": speed,
            "response_format": "pcm",
        }
        if language and language.strip():
            payload["language"] = language.strip()
        if deterministic:
            payload["deterministic"] = True

        try:
            timeout_cfg = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout_cfg) as client:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    return resp.content
                detail = self._extract_error_detail(resp)
                if 400 <= resp.status_code < 500:
                    raise HTTPException(status_code=resp.status_code, detail=detail)
                logger.error("load-tts HTTP error %d: %s", resp.status_code, detail)
                raise ProviderUnavailableError("load-tts", details=detail)
        except HTTPException:
            raise
        except httpx.TimeoutException:
            raise ProviderTimeoutError("load-tts")
        except httpx.RequestError as exc:
            raise ProviderUnavailableError("load-tts", details=str(exc))

    async def stream_http_loadtts(
        self,
        text: str,
        model_id: str,
        voice_id: str = "default",
        speed: float = 1.0,
        language: Optional[str] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Stream raw PCM chunks from a load-tts backend via HTTP chunked streaming.

        Opens the upstream request before yielding so 4xx errors raise HTTPException
        before the caller commits HTTP 200 headers.
        """
        from fastapi import HTTPException

        port = self._resolve_loadtts_port(model_id)
        target_voice = voice_id or "default"
        url = f"http://127.0.0.1:{port}/v1/text-to-speech/{target_voice}/stream"
        payload: Dict[str, object] = {
            "text": text,
            "model_id": model_id,
            "voice_settings": {"speed": speed},
        }
        if language and language.strip():
            payload["language"] = language.strip()

        timeout_cfg = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)
        client = httpx.AsyncClient(timeout=timeout_cfg)
        stream_ctx = client.stream("POST", url, json=payload)
        try:
            resp = await stream_ctx.__aenter__()
        except httpx.TimeoutException:
            await client.aclose()
            raise ProviderTimeoutError("load-tts")
        except httpx.RequestError as exc:
            await client.aclose()
            raise ProviderUnavailableError("load-tts", details=str(exc))

        if resp.status_code != 200:
            raw = await resp.aread()
            detail = self._extract_error_detail(resp, raw)
            status = resp.status_code
            await stream_ctx.__aexit__(None, None, None)
            await client.aclose()
            if 400 <= status < 500:
                raise HTTPException(status_code=status, detail=detail)
            raise ProviderUnavailableError("load-tts", details=detail)

        async def _iter_chunks() -> AsyncGenerator[bytes, None]:
            try:
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await stream_ctx.__aexit__(None, None, None)
                await client.aclose()

        return _iter_chunks()

    async def _list_voices_loadtts(self, model_id: str) -> List[Voice]:
        """Fetch voices from a load-tts model running on its own port."""
        import json as _json
        from pathlib import Path as _Path

        model_name = model_id.split(":", 1)[1] if ":" in model_id else model_id
        registry_path = _Path("models/tts/registry.json")
        if not registry_path.is_file():
            return [Voice(voice_id="default", name="Default", category="premade")]

        reg = _json.loads(registry_path.read_text(encoding="utf-8"))
        entry = reg.get(model_name) or next(
            (v for k, v in reg.items() if k.lower() == model_name.lower()), None
        )
        if not entry or entry.get("status") != "running" or not entry.get("port"):
            return [Voice(voice_id="default", name="Default", category="premade")]

        port = entry["port"]
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(f"http://127.0.0.1:{port}/v1/voices")
                if resp.status_code == 200:
                    data = resp.json()
                    voices_data = data if isinstance(data, list) else data.get("voices", [])
                    return [
                        Voice(
                            voice_id=v.get("id", v.get("voice_id", "default")),
                            name=v.get("name", "Default"),
                            category=v.get("category", "premade"),
                            gender=v.get("gender"),
                            language=v.get("language"),
                            settings=VoiceSettings(speed=1.0),
                        )
                        for v in voices_data
                    ] or [Voice(voice_id="default", name="Default", category="premade")]
        except Exception:
            pass
        return [Voice(voice_id="default", name="Default", category="premade")]

    async def stream_synthesis_ws(
        self,
        text_generator: AsyncGenerator[str, None],
        voice_id: Optional[str] = None,
        model_id: Optional[str] = None,
        speed: float = 1.0,
        language: Optional[str] = None,
    ) -> AsyncGenerator[bytes, None]:
        """Upstream WebSocket speech synthesis streaming raw PCM chunks with HTTP fallback."""
        target_voice = voice_id or settings.LOCAL_TTS_VOICE_ID
        target_model = model_id or settings.LOCAL_TTS_MODEL
        target_voice, fallback_voice = await self._resolve_voice(target_voice, target_model)
        if fallback_voice:
            logger.warning(
                "WS TTS voice fallback active: requested='%s' substituted='%s' engine='%s'",
                voice_id or settings.LOCAL_TTS_VOICE_ID,
                fallback_voice,
                target_model,
            )
        is_loadtts = bool(target_model and target_model.lower().startswith("loadtts:"))
        gate = await get_tts_gate(target_model)
        async with gate:
            if is_loadtts:
                port = self._resolve_loadtts_port(target_model)
                lang_qs = f"?language={language.strip()}" if (language and language.strip()) else ""
                ws_url = f"ws://127.0.0.1:{port}/v1/text-to-speech/{target_voice}/stream-input{lang_qs}"
            else:
                ws_url = f"{self.ws_base_url}/v1/text-to-speech/{target_voice}/stream-input?model_id={target_model}"

            buffered_text: List[str] = []
            yielded_any_pcm = False

            try:
                async with websockets.connect(ws_url) as ws:
                    # 1. Send Beginning of Stream (BOS)
                    bos_msg = json.dumps(
                        {"text": " ", "voice_settings": {"speed": speed}}
                    )
                    await ws.send(bos_msg)

                    # 2. Producer task: feed text chunks with flush=True to trigger real-time synthesis
                    async def text_sender():
                        try:
                            async for chunk in text_generator:
                                buffered_text.append(chunk)
                                if chunk.strip():
                                    msg_obj: Dict[str, Any] = {"text": chunk, "flush": True}
                                    if language and language.strip():
                                        msg_obj["language"] = language.strip()
                                    await ws.send(json.dumps(msg_obj))
                            # Send End of Stream (EOS)
                            await ws.send(json.dumps({"text": ""}))
                        except asyncio.CancelledError:
                            pass
                        except Exception as e:
                            logger.error(
                                "Error in text sender to local-tts: %s", str(e)
                            )

                    sender_task = asyncio.create_task(text_sender())

                    # 3. Consumer loop: receive JSON frames containing base64 audio
                    try:
                        async for raw_msg in ws:
                            if isinstance(raw_msg, str):
                                data = json.loads(raw_msg)
                                audio_b64 = data.get("audio")
                                if audio_b64:
                                    pcm_bytes = base64.b64decode(audio_b64)
                                    yielded_any_pcm = True
                                    yield pcm_bytes
                                if data.get("isFinal"):
                                    break
                    finally:
                        sender_task.cancel()
                        try:
                            await sender_task
                        except (asyncio.CancelledError, Exception):
                            pass

            except (ConnectionClosedOK, asyncio.CancelledError):
                logger.info("local-tts WebSocket session closed or cancelled cleanly")
                return
            except ConnectionClosed as cc:
                if cc.rcvd and cc.rcvd.code == 1000:
                    return
                logger.warning("local-tts WebSocket disconnected unexpectedly (%s)", cc)
                if not yielded_any_pcm:
                    full_text = "".join(buffered_text).strip()
                    if full_text:
                        logger.info(
                            "Executing HTTP fallback speech synthesis (%d chars)",
                            len(full_text),
                        )
                        try:
                            fallback_pcm = await self.synthesize_http(
                                text=full_text,
                                voice_id=target_voice,
                                model_id=target_model,
                                speed=speed,
                                language=language,
                                _gate_already_held=True,
                            )
                            if fallback_pcm:
                                yield fallback_pcm
                                return
                        except Exception as http_exc:
                            logger.error(
                                "HTTP synthesis fallback also failed: %s", http_exc
                            )
                raise ProviderUnavailableError("local-tts WebSocket", details=str(cc))
            except Exception as exc:
                logger.error("local-tts WebSocket error (%s)", exc)
                if not yielded_any_pcm:
                    full_text = "".join(buffered_text).strip()
                    if full_text:
                        logger.info(
                            "Executing HTTP fallback speech synthesis (%d chars)",
                            len(full_text),
                        )
                        try:
                            fallback_pcm = await self.synthesize_http(
                                text=full_text,
                                voice_id=target_voice,
                                model_id=target_model,
                                speed=speed,
                                language=language,
                                _gate_already_held=True,
                            )
                            if fallback_pcm:
                                yield fallback_pcm
                                return
                        except Exception as http_exc:
                            logger.error(
                                "HTTP synthesis fallback also failed: %s", http_exc
                            )
                raise ProviderUnavailableError("local-tts WebSocket", details=str(exc))

    async def list_voices(self, model_id: Optional[str] = None) -> List[Voice]:
        """Fetch available voices for any local-tts engine with retry and cache."""
        target_model = model_id or settings.LOCAL_TTS_MODEL or "kokoro"

        # Route load-tts models to their own port
        if target_model and target_model.lower().startswith("loadtts:"):
            return await self._list_voices_loadtts(target_model)

        url = f"{self.http_base_url}/v1/voices?model_id={target_model}"
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=4.0) as client:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        payload = resp.json()
                        voices_data = (
                            payload
                            if isinstance(payload, list)
                            else payload.get("voices", [])
                        )
                        voices = [
                            Voice(
                                voice_id=v.get("voice_id", v.get("id")),
                                name=v.get("name", "Unknown"),
                                category=v.get("category", "premade"),
                                settings=VoiceSettings(
                                    speed=v.get("settings", {}).get("speed", 1.0)
                                ),
                            )
                            for v in voices_data
                            if v.get("voice_id") or v.get("id")
                        ]
                        if voices:
                            LocalTTSClient._cached_voices = voices
                            return voices
            except Exception as exc:
                if attempt == 0:
                    await asyncio.sleep(1.0)
                else:
                    logger.warning(
                        "Failed to reach local-tts for voices (attempt %d): %s",
                        attempt + 1,
                        exc,
                    )

        if LocalTTSClient._cached_voices:
            logger.info(
                "Returning %d cached voices while local-tts recovers",
                len(LocalTTSClient._cached_voices),
            )
            return LocalTTSClient._cached_voices

        # Fallback to OpenAI-style /v1/audio/voices if available
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                oa_resp = await client.get(f"{self.http_base_url}/v1/audio/voices")
                if oa_resp.status_code == 200:
                    oa_data = oa_resp.json()
                    voices_data = (
                        oa_data if isinstance(oa_data, list) else oa_data.get("voices", [])
                    )
                    oa_voices = [
                        Voice(
                            voice_id=v.get("voice_id", v.get("id")),
                            name=v.get("name", "Unknown"),
                            category="premade",
                            settings=VoiceSettings(speed=1.0),
                        )
                        for v in voices_data
                        if v.get("voice_id") or v.get("id")
                    ]
                    if oa_voices:
                        LocalTTSClient._cached_voices = oa_voices
                        return oa_voices
        except Exception:
            pass

        logger.warning("Could not fetch voices from local-tts, returning empty list")
        return []

    async def list_models(self) -> List[Dict[str, str]]:
        """Fetch available TTS engine models from local-tts."""
        url = f"{self.http_base_url}/v1/models"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_models = (
                        data if isinstance(data, list) else data.get("models", [])
                    )
                    discovered = [
                        {
                            "id": m.get("model_id") or m.get("id"),
                            "name": m.get("name") or m.get("model_id") or m.get("id"),
                        }
                        for m in raw_models
                        if (m.get("model_id") or m.get("id"))
                    ]
                    if discovered:
                        return discovered
        except Exception:
            pass
        default_model = settings.LOCAL_TTS_MODEL or "kokoro"
        return [{"id": default_model, "name": default_model}]
