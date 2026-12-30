"""ElevenLabs-compatible Text-to-Speech endpoints with extended metadata."""

import re
import time
from typing import Dict, Optional, Any
from fastapi import APIRouter, Depends, Response, Body, HTTPException, Query
from fastapi.responses import StreamingResponse
from app.core.config import settings
from app.core.errors import PayloadTooLargeError
from app.core.limits import tts_limiter
from app.core.security import require_scope, require_admin_key
from app.services.key_manager import KeyManager, ApiKeyRecord
from app.providers.localtts_client import LocalTTSClient
from app.schemas.voice import TTSModelListResponse, TTSRequest
from app.services.model_registry import model_registry
from app.services.residency_manager import residency_manager

router = APIRouter(tags=["Text-to-Speech"])
tts_client = LocalTTSClient()

# In-memory voice overrides: {voice_id: {gender, name}}
_VOICE_OVERRIDES: Dict[str, Dict[str, str]] = {}


def infer_voice_metadata(voice_id: str, engine: str = "kokoro") -> Dict[str, str]:
    """Infer gender and language/accent from Kokoro naming conventions, or return generic metadata."""
    if engine.lower() in ("kokoro", "kokoro-82m", "default"):
        match = re.match(r"^([a-z])([fm])_(.+)$", voice_id)
        if match:
            accent_code, gender_code, base_name = match.groups()
            gender = "female" if gender_code == "f" else "male"
            language_map = {
                "a": "en-us",
                "b": "en-gb",
                "j": "ja",
                "z": "zh",
                "e": "es",
                "f": "fr",
                "h": "hi",
                "i": "it",
                "p": "pt",
            }
            lang = language_map.get(accent_code, "en")
            clean_name = base_name.replace("_", " ").title()
            return {"gender": gender, "language": lang, "inferred_name": clean_name}

    return {"gender": "unknown", "language": "en", "inferred_name": voice_id}


@router.post("/v1/text-to-speech/stream")
@router.post("/v1/text-to-speech/{voice_id}/stream")
async def text_to_speech_stream(
    request: TTSRequest,
    voice_id: Optional[str] = "af_heart",
    key: ApiKeyRecord = Depends(require_scope("tts")),
):
    target_voice = (voice_id or settings.LOCAL_TTS_VOICE_ID or "af_heart").strip() or "af_heart"
    target_engine = settings.resolve_tts_engine(request.model_id, request.language)
    if target_engine.lower().startswith("loadtts:"):
        raise HTTPException(
            status_code=400,
            detail=f"TTS engine '{target_engine}' is not installed on this deployment.",
        )

    from app.services.model_registry import is_tts_language_supported

    lang_ok, supported_langs = is_tts_language_supported(target_engine, request.language)
    if not lang_ok:
        raise HTTPException(
            status_code=400,
            detail=(
                f"TTS engine '{target_engine}' does not support language '{request.language}'. "
                f"Supported: {', '.join(supported_langs)}"
            ),
        )

    is_avail, unavail_reason = await model_registry.probe_tts_engine(target_engine)
    if not is_avail:
        raise HTTPException(
            status_code=400,
            detail=f"TTS engine '{target_engine}' is not available: {unavail_reason or 'weights missing or engine failed'}",
        )

    await KeyManager.check_quota(key, cost_type="audio")
    KeyManager.check_model_allowed(key, target_engine)
    if len(request.text) > settings.MAX_TTS_TEXT_CHARS:
        raise PayloadTooLargeError(
            f"TTS text length ({len(request.text)} characters) exceeds limit of {settings.MAX_TTS_TEXT_CHARS}"
        )

    start_t = time.time()
    speed = request.voice_settings.speed if request.voice_settings else 1.0
    deterministic = bool(request.voice_settings.deterministic) if request.voice_settings else False
    status_code = 200
    pcm_bytes = b""
    finish_reason = "stop"
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    residency_manager.track_request_start(target_engine)
    try:
        async with tts_limiter.acquire(
            key_id=key.id, backend="tts", max_concurrent=key.max_concurrent
        ) as lease:
            try:
                if target_engine.lower().startswith("loadtts:"):
                    stream_iter = await tts_client.stream_http_loadtts(
                        text=request.text,
                        model_id=target_engine,
                        voice_id=target_voice,
                        speed=speed,
                        language=request.language,
                    )
                    headers = {
                        "Content-Type": "audio/pcm;rate=24000;encoding=signed-int;bits=16",
                        "x-audio-sample-rate": "24000",
                        "x-audio-format": "s16le",
                        "x-audio-channels": "1",
                    }
                    return StreamingResponse(
                        stream_iter, media_type="audio/pcm", headers=headers
                    )

                pcm_bytes, fallback_voice = await tts_client.synthesize_http_with_meta(
                    text=request.text,
                    voice_id=target_voice,
                    model_id=target_engine,
                    speed=speed,
                    language=request.language,
                    deterministic=deterministic,
                )
                headers = {
                    "Content-Type": "audio/pcm;rate=24000;encoding=signed-int;bits=16",
                    "x-audio-sample-rate": "24000",
                    "x-audio-format": "s16le",
                    "x-audio-channels": "1",
                }
                if fallback_voice:
                    headers["x-voice-fallback"] = fallback_voice
                return Response(
                    content=pcm_bytes, media_type="audio/pcm", headers=headers
                )
            except Exception as e:
                status_code = getattr(e, "status_code", 502)
                finish_reason = "error"
                error_code = getattr(e, "code", None)
                error_message = str(e)
                from app.core.errors import AppError
                if isinstance(e, (AppError, HTTPException)):
                    raise
                from app.core.errors import ProviderUnavailableError
                raise ProviderUnavailableError("local-tts", details=str(e))
            finally:
                dur_ms = (time.time() - start_t) * 1000.0
                # 24kHz 16-bit mono = 48,000 bytes/sec
                audio_sec = round(len(pcm_bytes) / 48000.0, 2)
                audio_output_ms = round((len(pcm_bytes) / 48000.0) * 1000.0, 2)
                rtf = round(dur_ms / audio_output_ms, 4) if audio_output_ms > 0 else None
                await KeyManager.log_usage(
                    key.id,
                    f"/v1/text-to-speech/{target_voice}/stream",
                    dur_ms,
                    audio_sec,
                    status_code,
                    ttfb_ms=round(dur_ms, 2) if pcm_bytes else None,
                    model=target_engine,
                    profile_id=key.profile_id,
                    key_name=key.name,
                    stage="TTS",
                    engine=target_engine,
                    streaming=False,
                    finish_reason=finish_reason,
                    queue_wait_ms=lease.queue_wait_ms,
                    rtf=rtf,
                    audio_output_ms=audio_output_ms,
                    sample_rate_hz=24000,
                    input_characters=len(request.text),
                    voice=target_voice,
                    audio_format="pcm_s16le",
                    bytes_in=len(request.text.encode("utf-8")),
                    bytes_out=len(pcm_bytes),
                    active_concurrency=lease.active_concurrency,
                    error_code=error_code,
                    error_message=error_message,
                )
    finally:
        residency_manager.track_request_end(target_engine)


@router.get("/v1/voices")
async def get_voices(
    engine: Optional[str] = Query(None),
    model_id: Optional[str] = Query(None),
    key: ApiKeyRecord = Depends(require_scope("tts")),
):
    raw_engine = (engine or model_id or "").strip()
    target_engine = (
        settings.LOCAL_TTS_MODEL or "kokoro"
        if raw_engine.lower() in ("", "default")
        else raw_engine
    )

    is_avail, _ = await model_registry.probe_tts_engine(target_engine)
    if not is_avail:
        return {"voices": []}

    raw_voices = await tts_client.list_voices(model_id=target_engine)
    if not raw_voices and target_engine.lower() in ("kokoro", "kokoro-82m"):
        from app.schemas.voice import Voice, VoiceSettings

        raw_voices = [
            Voice(
                voice_id="af_heart",
                name="Heart",
                category="female",
                settings=VoiceSettings(speed=1.0),
            )
        ]
    enriched = []

    for v in raw_voices:
        vid = v.voice_id
        meta = infer_voice_metadata(vid, engine=target_engine)
        override = _VOICE_OVERRIDES.get(vid, {})

        gender = override.get(
            "gender",
            v.gender
            if (getattr(v, "gender", None) and v.gender != "unknown")
            else (v.category if v.category in ("female", "male") else meta["gender"]),
        )
        name = override.get(
            "name", v.name if v.name != "Unknown" else meta["inferred_name"]
        )
        source = "manual" if vid in _VOICE_OVERRIDES else "inferred"

        enriched.append(
            {
                "voice_id": vid,
                "name": name,
                "category": v.category,
                "gender": gender,
                "language": getattr(v, "language", None) or meta["language"],
                "engine": target_engine,
                "backend": target_engine,
                "sample_rate": 24000,
                "endpoint": "POST /v1/text-to-speech/{voice_id}/stream",
                "source": source,
                "settings": {"speed": v.settings.speed if v.settings else 1.0},
            }
        )

    return {"voices": enriched}


@router.put("/v1/voices/{id}/meta")
async def update_voice_meta(
    id: str,
    payload: Dict[str, Any] = Body(...),
    admin: ApiKeyRecord = Depends(require_admin_key),
):
    _VOICE_OVERRIDES[id] = {
        "gender": payload.get("gender", "unknown"),
        "name": payload.get("name", id),
    }
    return {"status": "updated", "voice_id": id, "metadata": _VOICE_OVERRIDES[id]}


@router.post("/v1/voices/{id}/preview")
async def preview_voice(
    id: str,
    model_id: Optional[str] = Query(None),
    key: ApiKeyRecord = Depends(require_scope("tts")),
):
    target_engine = (
        settings.LOCAL_TTS_MODEL or "kokoro"
        if not model_id or model_id.strip().lower() in ("", "default")
        else model_id.strip()
    )
    sample_text = "Hello! This is a preview of my synthetic voice."
    try:
        pcm_bytes, fallback_voice = await tts_client.synthesize_http_with_meta(
            text=sample_text,
            voice_id=id,
            model_id=target_engine,
        )
        headers = {
            "Content-Type": "audio/pcm;rate=24000;encoding=signed-int;bits=16",
            "x-audio-sample-rate": "24000",
            "x-audio-format": "s16le",
            "x-audio-channels": "1",
        }
        if fallback_voice:
            headers["x-voice-fallback"] = fallback_voice
        return Response(content=pcm_bytes, media_type="audio/pcm", headers=headers)
    except Exception as e:
        from app.core.errors import AppError, ProviderUnavailableError
        if isinstance(e, (AppError, HTTPException)):
            raise
        raise ProviderUnavailableError("local-tts", details=str(e))


@router.get("/v1/tts/models", response_model=TTSModelListResponse)
async def get_tts_models(key: ApiKeyRecord = Depends(require_scope("tts"))):
    tts_models = await model_registry.list_models(task="tts", available=True)
    models = []
    for m in tts_models:
        langs = m.get("languages") or ["en"]
        models.append(
            {
                "id": m["id"],
                "name": m.get("display_name") or m["id"],
                "languages": langs,
                "language_selectable": len(langs) > 1,
            }
        )
    if not models:
        default_id = settings.LOCAL_TTS_MODEL or "kokoro"
        default_langs = ["en-us", "en-gb"] if "kokoro" in default_id.lower() else ["en"]
        models = [
            {
                "id": default_id,
                "name": default_id.title(),
                "languages": default_langs,
                "language_selectable": len(default_langs) > 1,
            }
        ]
    return TTSModelListResponse(models=models)
