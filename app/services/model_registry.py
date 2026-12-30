"""Unified Model Registry Service.

Single source of truth for model metadata, classification, and availability.
Classifies models using:
1. LocalAI capabilities (`GET /v1/models/capabilities`).
2. Streaming STT folder manifests (`model.json`) and file inference.
3. Live availability probes for TTS engines (verifying real weights vs dummy stubs).
4. Manual admin overrides stored in SQLite `model_overrides`.

Every picker, endpoint, and snippet in the dashboard queries this registry.
"""

from __future__ import annotations
import json
import time
import asyncio
import logging
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
import httpx
import aiosqlite

from app.core.config import settings
from app.storage.database import get_db

logger = logging.getLogger("voice_agent.models.registry")


def _resolve_tts_languages(model_id: str) -> List[str]:
    """Return supported language codes/names for built-in local-tts engines."""
    mid = (model_id or "").strip().lower()
    if "kokoro" in mid:
        return ["en-us", "en-gb"]
    if "qwen" in mid:
        return [
            "Auto",
            "Chinese",
            "English",
            "Japanese",
            "Korean",
            "German",
            "French",
            "Russian",
            "Portuguese",
            "Spanish",
            "Italian",
            "Beijing_Dialect",
            "Sichuan_Dialect",
        ]
    if "pocket" in mid:
        return ["en", "fr", "de", "it", "es", "pt"]
    if "kitten" in mid:
        return ["en"]
    return ["en"]


_LANG_ALIASES: Dict[str, str] = {
    "english": "en",
    "chinese": "zh",
    "mandarin": "zh",
    "japanese": "ja",
    "korean": "ko",
    "german": "de",
    "french": "fr",
    "russian": "ru",
    "portuguese": "pt",
    "spanish": "es",
    "italian": "it",
    "beijing_dialect": "zh",
    "sichuan_dialect": "zh",
    "malayalam": "ml",
    "hindi": "hi",
    "arabic": "ar",
}


def _norm_lang_code(lang: str) -> str:
    raw = (lang or "").strip().lower()
    if raw in _LANG_ALIASES:
        return _LANG_ALIASES[raw]
    return raw.split("-", 1)[0].split("_", 1)[0]


def is_tts_language_supported(model_id: str, language: Optional[str]) -> Tuple[bool, List[str]]:
    """Return (supported, display_languages) for built-in local-tts engines."""
    supported = _resolve_tts_languages(model_id)
    if not language or not language.strip():
        return True, supported
    req = language.strip().lower()
    if req in ("auto", "multilingual"):
        return True, supported
    req_norm = _norm_lang_code(req)
    supported_norms = {
        _norm_lang_code(s)
        for s in supported
        if s.strip().lower() != "auto"
    }
    return (req_norm in supported_norms), supported


class ModelRegistryService:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._models_cache: Optional[List[Dict[str, Any]]] = None
        self._cache_timestamp: float = 0.0
        self._cache_ttl: float = 60.0  # 1 minute auto-refresh
        self._tts_availability_cache: Dict[str, Tuple[bool, Optional[str], float]] = {}

    def invalidate_cache(self):
        self._models_cache = None
        self._cache_timestamp = 0.0

    async def get_manual_overrides(self) -> Dict[str, Dict[str, Any]]:
        """Fetch manual admin classification overrides from SQLite."""
        overrides: Dict[str, Dict[str, Any]] = {}
        try:
            async with get_db() as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    "SELECT model_id, task, kind, display_name FROM model_overrides"
                )
                rows = await cursor.fetchall()
                for r in rows:
                    overrides[r["model_id"].lower()] = {
                        "task": r["task"],
                        "kind": r["kind"],
                        "display_name": r["display_name"],
                    }
        except Exception as e:
            logger.warning("Error fetching model overrides: %s", e)
        return overrides

    async def probe_tts_engine(self, engine_id: str) -> Tuple[bool, Optional[str]]:
        """Probe local-tts to verify whether engine is registered without synthesizing audio."""
        now = time.time()
        cached = self._tts_availability_cache.get(engine_id.lower())
        if cached:
            # Cache positive hits for 5 mins, negative failures for 15s to allow recovery
            cache_ttl = 300.0 if cached[0] else 15.0
            if (now - cached[2]) < cache_ttl:
                return cached[0], cached[1]

        norm_id = (
            (settings.LOCAL_TTS_MODEL or "kokoro").lower()
            if engine_id.lower() == "default"
            else engine_id.lower()
        )

        # Check load-tts models first (prefixed with loadtts:)
        if norm_id.startswith("loadtts:"):
            try:
                registry_path = Path("models/tts/registry.json")
                if registry_path.is_file():
                    reg = json.loads(registry_path.read_text(encoding="utf-8"))
                    model_name = norm_id.split(":", 1)[1]
                    # Case-insensitive lookup (registry keys preserve original case)
                    entry = reg.get(model_name) or next(
                        (v for k, v in reg.items() if k.lower() == model_name.lower()), None
                    )
                    if entry and entry.get("status") == "running" and entry.get("port"):
                        health_url = f"http://127.0.0.1:{entry['port']}/health"
                        async with httpx.AsyncClient(timeout=2.0) as client:
                            resp = await client.get(health_url)
                            if resp.status_code == 200:
                                self._tts_availability_cache[engine_id.lower()] = (True, None, now)
                                return True, None
                reason = f"load-tts model '{norm_id}' is not running"
                self._tts_availability_cache[engine_id.lower()] = (False, reason, now)
                return False, reason
            except Exception:
                return True, None  # Assume available on probe failure

        url = f"{settings.LOCAL_TTS_HTTP_BASE_URL.rstrip('/')}/v1/models"
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    models = resp.json()
                    items = models if isinstance(models, list) else models.get("models", [])
                    model_ids = {
                        str(m.get("model_id") or m.get("id") or "").lower()
                        for m in items
                        if isinstance(m, dict)
                    }
                    if norm_id in model_ids or (norm_id == "kokoro-82m" and "kokoro" in model_ids):
                        self._tts_availability_cache[engine_id.lower()] = (
                            True,
                            None,
                            now,
                        )
                        return True, None
                    else:
                        reason = f"TTS engine '{engine_id}' not found in registered TTS engines: {model_ids}"
                        self._tts_availability_cache[engine_id.lower()] = (
                            False,
                            reason,
                            now,
                        )
                        return False, reason
                else:
                    reason = f"local-tts returned HTTP {resp.status_code}"
                    self._tts_availability_cache[engine_id.lower()] = (
                        False,
                        reason,
                        now,
                    )
                    return False, reason
        except httpx.TimeoutException:
            return True, None
        except Exception:
            return True, None

    async def scan_localai_models(self) -> List[Dict[str, Any]]:
        """Discover LocalAI models using /v1/models/capabilities and /system loaded models."""
        models: List[Dict[str, Any]] = []
        capabilities_map: Dict[str, Any] = {}
        loaded_ids: set = set()
        from app.core.config import get_localai_headers

        headers = get_localai_headers()

        # 1. Query live loaded processes and installed backends
        installed_backends: set = set()
        model_backend_map: Dict[str, str] = {}
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                sys_resp = await client.get(
                    f"{settings.LOCALAI_BASE_URL}/system", headers=headers
                )
                if sys_resp.status_code == 200:
                    sys_data = sys_resp.json()
                    for b in sys_data.get("backends", []):
                        installed_backends.add(b.lower())
                    for lm in sys_data.get("loaded_models", []):
                        mid = lm.get("id")
                        backend = lm.get("backend")
                        if mid:
                            loaded_ids.add(mid)
                            loaded_ids.add(mid.split(":")[0])
                            if backend:
                                model_backend_map[mid.lower()] = backend.lower()
                                model_backend_map[mid.lower().split(":")[0]] = backend.lower()
        except Exception:
            pass

        # 2. Query capabilities
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                cap_resp = await client.get(
                    f"{settings.LOCALAI_BASE_URL}/v1/models/capabilities",
                    headers=headers,
                )
                if cap_resp.status_code == 200:
                    for item in cap_resp.json().get("data", []):
                        mid = item.get("id")
                        if mid:
                            capabilities_map[mid] = item
        except Exception:
            pass

        # 3. Query all registered models in LocalAI
        all_localai: List[str] = []
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(
                    f"{settings.LOCALAI_BASE_URL}/v1/models", headers=headers
                )
                if resp.status_code == 200:
                    for m in resp.json().get("data", []):
                        mid = m.get("id")
                        if mid and mid not in all_localai:
                            all_localai.append(mid)
        except Exception:
            pass

        if not all_localai:
            models_dir_cfg = getattr(settings, "LOCALAI_MODELS_PATH", None)
            if models_dir_cfg:
                mdir = Path(str(models_dir_cfg))
                if mdir.is_dir():
                    for yp in sorted(mdir.glob("*.yaml")):
                        if yp.name.startswith("._"):
                            continue
                        if yp.stem and yp.stem not in all_localai:
                            all_localai.append(yp.stem)

        for mid in all_localai:
            lower_mid = mid.lower()
            if lower_mid in ("parakeet-cpp", "llama-cpp", "whisper-cpp", "piper", "vits", "localai") or any(
                p in lower_mid for p in ("ced-tiny", "diariz", "silero_vad")
            ):
                continue
            base_mid = mid.split(":")[0]
            cap_data = capabilities_map.get(mid) or capabilities_map.get(base_mid)
            caps = cap_data.get("capabilities") or [] if cap_data else []

            task = "other"
            kind = None
            runtime = "localai"
            confidence = "low"
            source = "unknown"

            backend = model_backend_map.get(lower_mid) or model_backend_map.get(base_mid.lower())
            if not backend:
                # Fall back to YAML backend field if model is not currently loaded in /system
                models_dir = Path(str(getattr(settings, "LOCALAI_MODELS_PATH", None) or "models"))
                for yp in (
                    models_dir / f"{mid}.yaml",
                    models_dir / f"{mid}.yml",
                    models_dir / "configs" / f"{mid}.yaml",
                    models_dir / "configs" / f"{mid}.yml",
                ):
                    if yp.is_file():
                        try:
                            from services.streaming_bridge.model_resolver import _parse_yaml_mapping
                            parsed_yaml = _parse_yaml_mapping(yp.read_text(encoding="utf-8", errors="replace"))
                            yb = str(parsed_yaml.get("backend") or "").strip().lower()
                            if yb:
                                backend = yb
                        except Exception:
                            pass
                        break

            is_embedding = (
                any(c in caps for c in ("embedding", "embeddings", "rerank", "reranker"))
                or any(k in lower_mid for k in ("embed", "bge-", "e5-", "gte-", "rerank", "reranker"))
            )

            if is_embedding:
                task = "embedding"
                runtime = backend or "llama.cpp"
                source = "metadata" if any(c in caps for c in ("embedding", "embeddings", "rerank")) else "file-inference"
                confidence = "high"
            elif any(c in caps for c in ("chat", "completion")) or any(
                k in lower_mid for k in ("llama", "qwen", "phi", "gemma", "mistral", "deepseek", "instruct", "chat", "llm")
            ):
                task = "llm"
                runtime = "llama.cpp"
                source = "metadata" if any(c in caps for c in ("chat", "completion")) else "file-inference"
                confidence = "high"
            elif (
                "transcript" in caps
                or (backend and any(b in backend for b in ("parakeet", "nemo-speech", "sherpa", "whisper")))
                or any(k in lower_mid for k in ("whisper", "parakeet", "asr", "stt", "crispasr", "eou"))
            ):
                task = "stt"
                if backend and "nemo" in backend:
                    runtime = "nemo-speech-cpp"
                elif (backend and "parakeet" in backend) or any(k in lower_mid for k in ("parakeet", "eou")):
                    runtime = "parakeet.cpp"
                elif (backend and ("zipformer" in backend or "sherpa" in backend)) or any(k in lower_mid for k in ("zipformer", "sherpa")):
                    runtime = "sherpa-onnx"
                else:
                    runtime = "whisper.cpp"

                from app.services.streaming_bridge_client import (
                    is_cache_aware_streaming_model,
                    is_ctc_decoder_model,
                )

                is_ctc = is_ctc_decoder_model(lower_mid)
                if runtime == "parakeet.cpp":
                    is_streaming = is_cache_aware_streaming_model(mid)
                else:
                    is_streaming = (
                        not is_ctc
                        and runtime != "nemo-speech-cpp"
                        and (
                            runtime == "sherpa-onnx"
                            or any(
                                k in lower_mid
                                for k in ("realtime", "streaming", "stream", "online", "eou", "zipformer", "sherpa")
                            )
                        )
                    )
                kind = "streaming" if is_streaming else "batch"
                source = "metadata" if "transcript" in caps else "file-inference"
                confidence = "high"
            elif "tts" in caps or any(k in lower_mid for k in ("vits", "piper")):
                task = "tts"
                runtime = "vits/piper"
                source = "metadata" if "tts" in caps else "file-inference"
                confidence = "high" if "tts" in caps else "medium"
            elif "vad" in caps or "silero" in lower_mid:
                task = "vad"
                runtime = "silero"
                source = "metadata"
                confidence = "high"
            else:
                # Default unknown LocalAI models to other
                task = "other"
                source = "unknown"
                confidence = "low"

            is_loaded = mid in loaded_ids or base_mid in loaded_ids
            is_available = True
            unavailable_reason = None
            if runtime in ("parakeet.cpp", "parakeet-cpp") or "parakeet" in lower_mid:
                if installed_backends and not any(
                    "parakeet" in b for b in installed_backends
                ):
                    is_available = False
                    unavailable_reason = (
                        "Missing backend: parakeet-cpp backend not installed in LocalAI"
                    )
            elif runtime in ("nemo-speech-cpp", "nemo-speech") or any(k in lower_mid for k in ("nemo", "nemotron")):
                if installed_backends and not any(
                    "nemo" in b for b in installed_backends
                ):
                    is_available = False
                    unavailable_reason = (
                        "Missing backend: nemo-speech-cpp backend not installed in LocalAI"
                    )
            elif runtime in ("whisper.cpp", "whisper"):
                if installed_backends and not any(
                    "whisper" in b for b in installed_backends
                ):
                    is_available = False
                    unavailable_reason = (
                        "Missing backend: whisper backend not installed in LocalAI"
                    )
            elif runtime in ("llama.cpp", "llama-cpp"):
                if installed_backends and not any(
                    "llama" in b for b in installed_backends
                ):
                    is_available = False
                    unavailable_reason = (
                        "Missing backend: llama-cpp backend not installed in LocalAI"
                    )

            if task == "stt":
                from app.services.streaming_bridge_client import resolve_stt_streaming_metadata
                meta = resolve_stt_streaming_metadata(mid, engine="localai", runtime=runtime)
                transports = meta["transports"]
                streaming_mode = meta["streaming_mode"]
                streaming_backend = meta["streaming_backend"]
            elif task == "llm":
                transports = ["chat_http"]
                streaming_mode = "none"
                streaming_backend = None
            elif task == "tts":
                transports = ["tts_http"]
                streaming_mode = "none"
                streaming_backend = None
            else:
                transports = []
                streaming_mode = "none"
                streaming_backend = None

            from app.api.gallery import detect_model_install_status
            install_status = detect_model_install_status(mid, installed_flag=True)
            if install_status in ("incomplete", "failed", "installing"):
                is_available = False
                if not unavailable_reason:
                    unavailable_reason = "Model file not downloaded"

            models.append(
                {
                    "id": mid,
                    "display_name": mid,
                    "family": base_mid,
                    "task": task,
                    "kind": kind,
                    "engine": "localai",
                    "runtime": runtime,
                    "backend": backend or runtime,
                    "params": "Unknown",
                    "languages": ["en"],
                    "size_mb": 500,
                    "license": "Open",
                    "installed": install_status == "installed",
                    "install_status": install_status,
                    "available": is_available,
                    "unavailable_reason": unavailable_reason,
                    "loaded": is_loaded,
                    "classification_source": source,
                    "classification_confidence": confidence,
                    "transports": transports,
                    "streaming_mode": streaming_mode,
                    "streaming_backend": streaming_backend,
                }
            )

        return models

    async def scan_streaming_stt_models(self) -> List[Dict[str, Any]]:
        """Discover streaming STT models via model.json manifests and folder inspection."""
        models: List[Dict[str, Any]] = []
        base_dir = Path("models/streaming-stt")
        if not base_dir.exists():
            return models

        for folder in base_dir.iterdir():
            if not folder.is_dir():
                continue

            manifest_path = folder / "model.json"
            if manifest_path.exists():
                try:
                    data = json.loads(manifest_path.read_text(encoding="utf-8"))
                    data.setdefault("installed", True)
                    data.setdefault("available", True)
                    data.setdefault("loaded", False)
                    data.setdefault("classification_source", "manifest")
                    data.setdefault("classification_confidence", "high")
                    data.setdefault("transports", ["ws_stream_native"])
                    data.setdefault("streaming_mode", "native")
                    data.setdefault("streaming_backend", "sherpa")
                    models.append(data)
                    continue
                except Exception as e:
                    logger.warning("Error reading manifest %s: %s", manifest_path, e)

            # File-inference backfill
            has_tokens = (folder / "tokens.txt").exists()
            onnx_files = list(folder.glob("*.onnx"))
            if has_tokens and len(onnx_files) >= 1:
                mid = folder.name
                infer_entry = {
                    "id": mid,
                    "display_name": mid.replace("-", " ").title(),
                    "family": "zipformer"
                    if "zipformer" in mid.lower()
                    else "transducer",
                    "task": "stt",
                    "kind": "streaming",
                    "engine": "streaming-stt",
                    "runtime": "sherpa-onnx",
                    "params": "20M" if "20m" in mid.lower() else "unknown",
                    "languages": ["en"],
                    "size_mb": 42,
                    "license": "Apache-2.0",
                    "installed": True,
                    "available": True,
                    "unavailable_reason": None,
                    "loaded": False,
                    "classification_source": "file-inference",
                    "classification_confidence": "medium",
                    "transports": ["ws_stream_native"],
                    "streaming_mode": "native",
                    "streaming_backend": "sherpa",
                }
                # Backfill model.json
                try:
                    manifest_path.write_text(
                        json.dumps(infer_entry, indent=2), encoding="utf-8"
                    )
                except Exception:
                    pass
                models.append(infer_entry)

        return models

    async def scan_local_tts_models(self) -> List[Dict[str, Any]]:
        """Discover local-tts models and probe availability for each."""
        models: List[Dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(
                    f"{settings.LOCAL_TTS_HTTP_BASE_URL.rstrip('/')}/v1/models"
                )
                if resp.status_code == 200:
                    raw = resp.json()
                    items = raw if isinstance(raw, list) else raw.get("models", [])
                    for item in items:
                        mid = item.get("model_id") or item.get("id")
                        if not mid:
                            continue
                        name = item.get("name") or mid.title()

                        # Run availability probe
                        is_avail, unavail_reason = await self.probe_tts_engine(mid)

                        models.append(
                            {
                                "id": mid,
                                "display_name": name,
                                "family": mid,
                                "task": "tts",
                                "kind": None,
                                "engine": "local-tts",
                                "runtime": "kokoro-onnx"
                                if "kokoro" in mid.lower()
                                else "local-tts",
                                "params": "82M"
                                if "kokoro" in mid.lower()
                                else "unknown",
                                "languages": _resolve_tts_languages(mid),
                                "size_mb": 350 if "kokoro" in mid.lower() else 100,
                                "license": "Apache-2.0",
                                "installed": True,
                                "available": is_avail,
                                "unavailable_reason": unavail_reason,
                                "loaded": is_avail,
                                "classification_source": "metadata",
                                "classification_confidence": "high",
                            }
                        )
        except Exception as e:
            logger.warning("Error scanning local-tts models: %s", e)

        # Also discover running load-tts models from registry.json
        try:
            registry_path = Path("models/tts/registry.json")
            if registry_path.is_file():
                reg_data = json.loads(registry_path.read_text(encoding="utf-8"))
                if isinstance(reg_data, dict):
                    for name, entry in reg_data.items():
                        if entry.get("status") != "running" or not entry.get("port"):
                            continue
                        # Verify the process is actually alive
                        pid = entry.get("pid")
                        if pid:
                            try:
                                import os as _os
                                _os.kill(int(pid), 0)
                            except OSError:
                                continue
                        mid = f"loadtts:{name}"
                        backend_type = str(entry.get("backend") or "").strip().lower()
                        model_type = str(entry.get("model_type") or "unknown").strip().lower()
                        runtime = "pytorch" if (backend_type == "pytorch" or model_type == "omnivoice") else "sherpa-onnx"
                        models.append({
                            "id": mid,
                            "display_name": f"{name} (load-tts)",
                            "family": entry.get("model_type", "unknown"),
                            "task": "tts",
                            "kind": None,
                            "engine": "load-tts",
                            "runtime": runtime,
                            "params": "unknown",
                            "languages": entry.get("languages", ["en"]),
                            "size_mb": entry.get("size_mb", 0),
                            "license": entry.get("license", "unknown"),
                            "installed": True,
                            "available": True,
                            "unavailable_reason": None,
                            "loaded": True,
                            "classification_source": "load-tts",
                            "classification_confidence": "high",
                            "_loadtts_port": entry["port"],
                        })
        except Exception as e:
            logger.warning("Error scanning load-tts registry: %s", e)

        return models

    async def list_models(
        self,
        task: Optional[str] = None,
        kind: Optional[str] = None,
        installed: Optional[bool] = None,
        available: Optional[bool] = None,
        backend: Optional[str] = None,
        streaming_mode: Optional[str] = None,
        include_unclassified: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return registered models with filtering applied."""
        async with self._lock:
            now = time.time()
            if (
                self._models_cache is None
                or (now - self._cache_timestamp) > self._cache_ttl
            ):
                # Refresh registry
                localai = await self.scan_localai_models()
                streaming = await self.scan_streaming_stt_models()
                tts = await self.scan_local_tts_models()

                combined: List[Dict[str, Any]] = []
                seen_ids: set = set()

                for m in streaming + tts + localai:
                    mid = m["id"]
                    if mid not in seen_ids:
                        seen_ids.add(mid)
                        combined.append(m)

                # Apply manual overrides
                overrides = await self.get_manual_overrides()
                for m in combined:
                    ovr = overrides.get(m["id"].lower())
                    if ovr:
                        if ovr.get("task"):
                            m["task"] = ovr["task"]
                        if ovr.get("kind") is not None:
                            m["kind"] = ovr["kind"]
                        if ovr.get("display_name"):
                            m["display_name"] = ovr["display_name"]
                        m["classification_source"] = "manual"
                        m["classification_confidence"] = "high"

                # Include manual overrides for models not discovered by engines
                for ovr_id, ovr in overrides.items():
                    if ovr_id not in seen_ids:
                        if ovr_id.lower() in ("parakeet-cpp", "llama-cpp", "whisper-cpp", "piper", "vits", "localai") or any(
                            p in ovr_id.lower() for p in ("ced-tiny", "diarization", "silero_vad")
                        ):
                            continue
                        seen_ids.add(ovr_id)
                        is_avail = True
                        unavail_reason = None

                        combined.append(
                            {
                                "id": ovr_id,
                                "display_name": ovr.get("display_name") or ovr_id,
                                "family": "custom",
                                "task": ovr.get("task", "other"),
                                "kind": ovr.get("kind"),
                                "engine": "custom",
                                "runtime": "custom",
                                "params": "custom",
                                "languages": ovr.get("languages") or ["en"],
                                "size_mb": 0,
                                "license": "unknown",
                                "installed": True,
                                "available": is_avail,
                                "unavailable_reason": unavail_reason,
                                "loaded": False,
                                "classification_source": "manual",
                                "classification_confidence": "high",
                            }
                        )

                self._models_cache = combined
                self._cache_timestamp = now

            models = list(self._models_cache)

        # Apply query filters
        filtered = []
        for m in models:
            mid_lower = m.get("id", "").lower()
            if mid_lower in ("parakeet-cpp", "llama-cpp", "whisper-cpp", "piper", "vits", "localai") or any(
                p in mid_lower for p in ("ced-tiny", "diariz", "silero_vad")
            ):
                continue
            if (
                not include_unclassified
                and m["task"] in ("other", "unknown")
                and not task
            ):
                continue
            if task and m["task"].lower() != task.lower():
                continue
            if kind and (m.get("kind") or "").lower() != kind.lower():
                continue
            if installed is not None and m.get("installed") != installed:
                continue
            if available is not None and m.get("available") != available:
                continue
            if backend:
                want_b = backend.strip().lower().replace(".", "-")
                cand_fields = [
                    str(m.get("backend") or ""),
                    str(m.get("runtime") or ""),
                    str(m.get("streaming_backend") or ""),
                    str(m.get("engine") or ""),
                ]
                if not any(
                    want_b == c.strip().lower().replace(".", "-")
                    or want_b in c.strip().lower().replace(".", "-")
                    for c in cand_fields
                    if c
                ):
                    continue
            if streaming_mode:
                if (m.get("streaming_mode") or "none").lower() != streaming_mode.strip().lower():
                    continue
            filtered.append(m)

        return filtered

    async def set_override(
        self,
        model_id: str,
        task: str,
        kind: Optional[str] = None,
        display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Save manual admin classification override."""
        async with get_db() as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO model_overrides (model_id, task, kind, display_name, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (model_id, task, kind, display_name),
            )
            await db.commit()

        self.invalidate_cache()
        return {
            "model_id": model_id,
            "task": task,
            "kind": kind,
            "display_name": display_name,
        }

    async def get_model_streaming_spec(self, model_id: str) -> Dict[str, Any]:
        """Return registry streaming metadata (transports, streaming_mode, streaming_backend)."""
        from app.services.streaming_bridge_client import resolve_stt_streaming_metadata

        models = await self.list_models()
        m_lower = model_id.lower().strip()
        for m in models:
            mid = m.get("id", "").lower()
            if mid == m_lower or (m_lower and (m_lower in mid or mid in m_lower)):
                transports = m.get("transports")
                backend = m.get("streaming_backend")
                mode = m.get("streaming_mode")
                if transports is not None and (backend is not None or "ws_stream_native" not in transports):
                    return {
                        "transports": transports,
                        "streaming_mode": mode or "none",
                        "streaming_backend": backend,
                    }
                return resolve_stt_streaming_metadata(
                    m.get("id", model_id),
                    engine=m.get("engine"),
                    runtime=m.get("runtime"),
                )
        return resolve_stt_streaming_metadata(model_id)

    async def get_model_transports(self, model_id: str) -> List[str]:
        """Return list of supported transports for model from registry."""
        spec = await self.get_model_streaming_spec(model_id)
        return list(spec.get("transports", []))


model_registry = ModelRegistryService()
