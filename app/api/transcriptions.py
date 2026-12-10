"""STT transcription endpoint."""

import time
from typing import Optional
from fastapi import APIRouter, Depends, File, Form, UploadFile
from app.core.config import settings
from app.core.errors import PayloadTooLargeError, BadRequestError
from app.core.limits import stt_limiter
from app.core.security import require_scope
from app.services.key_manager import KeyManager, ApiKeyRecord
from app.providers.localai_stt import LocalAISTTClient
from app.schemas.audio import TranscriptResponse

router = APIRouter(prefix="/v1/audio", tags=["Audio & STT"])
stt_client = LocalAISTTClient()


@router.post("/transcriptions", response_model=TranscriptResponse)
async def create_transcription(
    file: UploadFile = File(...),
    model: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    response_format: Optional[str] = Form("json"),
    key: ApiKeyRecord = Depends(require_scope("stt")),
):
    target_model = model or settings.LOCALAI_STT_MODEL
    await KeyManager.check_quota(key, cost_type="audio")
    KeyManager.check_model_allowed(key, target_model)
    if settings.LOCALAI_ALLOWED_STT_MODELS:
        allowed = [
            m.strip()
            for m in settings.LOCALAI_ALLOWED_STT_MODELS.split(",")
            if m.strip()
        ]
        from app.core.model_matching import is_model_allowed

        if not is_model_allowed(target_model, allowed):
            raise BadRequestError(
                f"Model '{target_model}' is not in allowed models list: {allowed}"
            )

    # Validate model task against registry (honest error mapping for wrong-type models)
    from app.services.model_registry import model_registry

    all_models = await model_registry.list_models(include_unclassified=True)
    matched = next(
        (
            m
            for m in all_models
            if m["id"].lower() == target_model.lower()
            or m["id"].split(":")[0].lower() == target_model.split(":")[0].lower()
        ),
        None,
    )
    if matched and matched.get("task") not in ("stt", "other", "unknown"):
        raise BadRequestError(
            f"Model '{target_model}' is an {matched.get('task').upper()} model, not an STT transcription model."
        )

    from app.services.residency_manager import residency_manager

    residency_manager.track_request_start(target_model)

    start_t = time.time()
    audio_content = await file.read()
    max_bytes = settings.MAX_AUDIO_UPLOAD_MB * 1024 * 1024
    if len(audio_content) > max_bytes:
        residency_manager.track_request_end(target_model)
        raise PayloadTooLargeError(
            f"Uploaded audio size ({len(audio_content)} bytes) exceeds limit of {settings.MAX_AUDIO_UPLOAD_MB}MB"
        )

    status_code = 200
    audio_seconds = 0.0
    output_chars = 0
    queue_wait_ms: Optional[float] = None
    active_concurrency: Optional[int] = None
    finish_reason = "stop"
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    used_native = False
    async with stt_limiter.acquire(
        key_id=key.id, backend="stt", max_concurrent=key.max_concurrent
    ) as lease:
        queue_wait_ms = lease.queue_wait_ms
        active_concurrency = lease.active_concurrency
        try:
            from app.services.streaming_bridge_client import (
                is_native_parakeet_eligible,
                native_service_enabled,
            )

            if is_native_parakeet_eligible(target_model) and native_service_enabled():
                used_native = True
                from app.providers.streaming_stt_client import StreamingSTTClient

                pcm_payload = (
                    audio_content[44:]
                    if (
                        audio_content.startswith(b"RIFF")
                        and len(audio_content) > 44
                        and audio_content[8:12] == b"WAVE"
                    )
                    else audio_content
                )
                resp = await StreamingSTTClient().transcribe(
                    audio_bytes=pcm_payload,
                    filename=file.filename or "audio.wav",
                    content_type=file.content_type or "audio/wav",
                    model=target_model,
                    language=language,
                )
            else:
                resp = await stt_client.transcribe(
                    audio_bytes=audio_content,
                    filename=file.filename or "audio.wav",
                    content_type=file.content_type or "audio/wav",
                    model=model,
                    language=language,
                )
            # Rough audio seconds approximation from 16-bit 16kHz mono (32,000 bytes/sec)
            audio_seconds = round(len(audio_content) / 32000.0, 2)
            resp_text = getattr(resp, "text", None)
            if isinstance(resp_text, str):
                output_chars = len(resp_text)
            return resp
        except Exception as e:
            status_code = getattr(e, "status_code", 500)
            finish_reason = "error"
            error_code = getattr(e, "code", None)
            error_message = str(e)
            raise
        finally:
            residency_manager.track_request_end(target_model)
            dur_ms = (time.time() - start_t) * 1000.0
            audio_input_ms = round((len(audio_content) / 32000.0) * 1000.0, 2)
            rtf = round(dur_ms / audio_input_ms, 4) if audio_input_ms > 0 else None
            await KeyManager.log_usage(
                key.id,
                "/v1/audio/transcriptions",
                dur_ms,
                audio_seconds,
                status_code,
                model=target_model,
                profile_id=key.profile_id,
                key_name=key.name,
                stage="STT",
                engine="parakeet.cpp" if used_native else "whisper.cpp",
                streaming=False,
                finish_reason=finish_reason,
                queue_wait_ms=queue_wait_ms,
                rtf=rtf,
                audio_input_ms=audio_input_ms,
                sample_rate_hz=16000,
                output_characters=output_chars,
                bytes_in=len(audio_content),
                active_concurrency=active_concurrency,
                error_code=error_code,
                error_message=error_message,
            )
