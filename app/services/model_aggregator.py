"""Backend model and capability aggregator for developer-facing discovery endpoints."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.services.model_registry import model_registry

logger = logging.getLogger(__name__)

_BACKEND_TIMEOUT_S = 1.5


async def _fetch_bridge_stt_models(timeout: float = _BACKEND_TIMEOUT_S) -> List[Dict[str, Any]]:
    """Query the Parakeet native streaming bridge (:8089/models) with graceful fallback."""
    bridge_url = getattr(settings, "STREAMING_BRIDGE_URL", "http://127.0.0.1:8089").rstrip("/")
    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{bridge_url}/models")
            if resp.status_code != 200:
                return results
            payload = resp.json()
            raw_models = payload.get("models") if isinstance(payload, dict) else payload
            if not isinstance(raw_models, list):
                return results
            for item in raw_models:
                if isinstance(item, str):
                    mid = item
                    cache_aware = True
                    langs = ["en"]
                elif isinstance(item, dict):
                    mid = str(item.get("id") or item.get("model") or "").strip()
                    cache_aware = bool(item.get("cache_aware", True))
                    langs = list(item.get("languages") or ["en"])
                else:
                    continue
                if not mid:
                    continue
                results.append(
                    {
                        "id": mid,
                        "backend": "parakeet-native",
                        "type": "streaming",
                        "cache_aware": cache_aware,
                        "languages": langs,
                        "endpoint": "ws:///v1/audio/transcriptions/stream",
                        "available": True,
                    }
                )
    except Exception as exc:
        logger.debug("Bridge /models probe failed (graceful fallback): %s", exc)
    return results


async def _fetch_sherpa_stt_models(timeout: float = _BACKEND_TIMEOUT_S) -> List[Dict[str, Any]]:
    """Query Sherpa-ONNX streaming STT (:8088) with graceful fallback."""
    sherpa_url = getattr(settings, "STREAMING_STT_URL", "http://127.0.0.1:8088").rstrip("/")
    results: List[Dict[str, Any]] = []
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            models_resp = await client.get(f"{sherpa_url}/models")
            if models_resp.status_code == 200:
                payload = models_resp.json()
                raw_models = payload.get("models") if isinstance(payload, dict) else payload
                if isinstance(raw_models, list):
                    for item in raw_models:
                        mid = item if isinstance(item, str) else (item.get("id") or item.get("model") if isinstance(item, dict) else None)
                        if mid:
                            results.append(
                                {
                                    "id": str(mid),
                                    "backend": "sherpa-onnx",
                                    "type": "streaming",
                                    "cache_aware": False,
                                    "languages": ["en"],
                                    "endpoint": "ws:///v1/audio/transcriptions/stream",
                                    "available": True,
                                }
                            )
            if not results:
                health_resp = await client.get(f"{sherpa_url}/health")
                if health_resp.status_code == 200:
                    hdata = health_resp.json()
                    mid = hdata.get("model") or settings.STREAMING_STT_DEFAULT_MODEL
                    if mid:
                        results.append(
                            {
                                "id": str(mid),
                                "backend": "sherpa-onnx",
                                "type": "streaming",
                                "cache_aware": False,
                                "languages": [settings.STREAMING_STT_LANGUAGE or "en"],
                                "endpoint": "ws:///v1/audio/transcriptions/stream",
                                "available": True,
                            }
                        )
    except Exception as exc:
        logger.debug("Sherpa-ONNX probe failed (graceful fallback): %s", exc)
    return results


async def _fetch_registry_stt_models() -> List[Dict[str, Any]]:
    """Fetch STT models from unified model_registry (LocalAI + YAML configs)."""
    results: List[Dict[str, Any]] = []
    try:
        registered = await model_registry.list_models(task="stt", include_unclassified=False)
        for m in registered:
            mid = m.get("id")
            if not mid:
                continue
            streaming_mode = m.get("streaming_mode", "none")
            backend = m.get("backend") or m.get("engine") or "localai"
            is_streaming = streaming_mode == "native" or m.get("kind") == "streaming"
            is_parakeet = "parakeet" in mid.lower() or "parakeet" in str(backend).lower()
            is_sherpa = "sherpa" in mid.lower() or "sherpa" in str(backend).lower()

            if is_parakeet and is_streaming:
                mapped_backend = "parakeet-native"
                cache_aware = True
            elif is_sherpa:
                mapped_backend = "sherpa-onnx"
                cache_aware = False
            else:
                mapped_backend = "localai" if "whisper" in str(backend).lower() or backend == "local" else str(backend)
                cache_aware = False

            results.append(
                {
                    "id": mid,
                    "backend": mapped_backend,
                    "type": "streaming" if is_streaming else "batch",
                    "cache_aware": cache_aware,
                    "languages": ["en"] if is_streaming else ["en", "auto"],
                    "endpoint": (
                        "ws:///v1/audio/transcriptions/stream"
                        if is_streaming
                        else "POST /v1/audio/transcriptions"
                    ),
                    "available": bool(m.get("available", True)),
                }
            )
    except Exception as exc:
        logger.debug("Registry STT model lookup failed: %s", exc)
    return results


async def list_stt_models() -> List[Dict[str, Any]]:
    """Aggregate STT models across Parakeet bridge, Sherpa-ONNX, and LocalAI/registry."""
    bridge_res, sherpa_res, registry_res = await asyncio.gather(
        _fetch_bridge_stt_models(),
        _fetch_sherpa_stt_models(),
        _fetch_registry_stt_models(),
        return_exceptions=True,
    )

    by_id: Dict[str, Dict[str, Any]] = {}
    for source in (registry_res, sherpa_res, bridge_res):
        if isinstance(source, BaseException):
            continue
        for entry in source:
            mid = entry["id"]
            # Live bridge/sherpa entries take precedence over static registry entries
            if mid not in by_id or entry["type"] == "streaming":
                by_id[mid] = entry

    return list(by_id.values())


async def get_capabilities() -> Dict[str, Any]:
    """Return a developer-friendly overview of platform STT, TTS, and audio capabilities."""
    stt_models = await list_stt_models()
    engines: List[str] = []
    for m in stt_models:
        b = m.get("backend")
        if b == "localai":
            b = "localai-whisper"
        if b and b not in engines:
            engines.append(b)
    if not engines:
        engines = ["parakeet-native", "sherpa-onnx", "localai-whisper"]

    streaming_models = [m for m in stt_models if m.get("type") == "streaming"]
    default_stt = (
        streaming_models[0]["id"]
        if streaming_models
        else (
            settings.STREAMING_STT_DEFAULT_MODEL
            if settings.STT_STREAM_ENABLED
            else settings.LOCALAI_STT_MODEL
        )
    )

    return {
        "stt": {
            "streaming": bool(settings.STT_STREAM_ENABLED or settings.STT_STREAM_NATIVE_ENABLED or streaming_models),
            "batch": True,
            "engines": engines,
            "default_model": default_stt,
            "batch_default_model": settings.LOCALAI_STT_MODEL,
        },
        "tts": {
            "streaming": True,
            "engines": [settings.LOCAL_TTS_MODEL or "kokoro"],
            "default_voice": settings.LOCAL_TTS_VOICE_ID,
        },
        "supported_audio": {
            "input_format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
        },
        "endpoints": {
            "stt_batch": "POST /v1/audio/transcriptions",
            "stt_stream": "ws:///v1/audio/transcriptions/stream",
            "tts_stream": "POST /v1/text-to-speech/{voice_id}/stream",
            "voice_stream": "ws:///v1/voice/stream",
            "models_stt": "GET /v1/models/stt",
            "voices": "GET /v1/voices",
            "capabilities": "GET /v1/capabilities",
        },
    }
