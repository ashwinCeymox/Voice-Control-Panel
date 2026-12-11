"""Chat completions endpoint proxying to LocalAI."""

import json
import time
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from app.core.config import settings
from app.core.errors import BadRequestError
from app.core.limits import llm_limiter
from app.core.security import require_scope
from app.services.key_manager import KeyManager, ApiKeyRecord
from app.providers.localai_llm import LocalAILLMClient
from app.schemas.chat import ChatCompletionRequest, ChatCompletionResponse

router = APIRouter(prefix="/v1/chat", tags=["Chat & LLM"])
llm_client = LocalAILLMClient()


@router.post("/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    request: ChatCompletionRequest,
    key: ApiKeyRecord = Depends(require_scope("llm")),
):
    target_model = request.model or settings.LOCALAI_LLM_MODEL
    await KeyManager.check_quota(key, cost_type="tokens")
    KeyManager.check_model_allowed(key, target_model)
    if settings.LOCALAI_ALLOWED_LLM_MODELS:
        allowed = [
            m.strip()
            for m in settings.LOCALAI_ALLOWED_LLM_MODELS.split(",")
            if m.strip()
        ]
        from app.core.model_matching import is_model_allowed

        if not is_model_allowed(target_model, allowed):
            raise BadRequestError(
                f"Model '{target_model}' is not in allowed models list: {allowed}"
            )

    # Validate model task against regi
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # 
    # stry (honest error mapping for wrong-type models)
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
    if matched and matched.get("task") not in ("llm", "other", "unknown"):
        raise BadRequestError(
            f"Model '{target_model}' is an {matched.get('task').upper()} model, not a valid LLM chat model."
        )

    from app.services.residency_manager import residency_manager

    residency_manager.track_request_start(target_model)

    start_t = time.time()
    mono_start = time.monotonic()
    status_code = 200
    token_count = 0.0
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    ttfb_ms: Optional[float] = None
    finish_reason = "stop"
    error_code: Optional[str] = None
    error_message: Optional[str] = None

    async with llm_limiter.acquire(
        key_id=key.id, backend="llm", max_concurrent=key.max_concurrent
    ) as lease:
        if request.stream:

            async def event_generator():
                nonlocal token_count, ttfb_ms, finish_reason, error_code, error_message, status_code
                bytes_out = 0
                try:
                    messages_dict = [m.model_dump() for m in request.messages]
                    async for delta in llm_client.stream_tokens(
                        messages=messages_dict,
                        model=request.model,
                        temperature=request.temperature or 0.7,
                    ):
                        if ttfb_ms is None:
                            ttfb_ms = round((time.monotonic() - mono_start) * 1000.0, 2)
                        token_count += 1
                        chunk_data = {
                            "id": "chatcmpl-stream",
                            "object": "chat.completion.chunk",
                            "choices": [{"delta": {"content": delta}}],
                        }
                        frame = f"data: {json.dumps(chunk_data)}\n\n"
                        bytes_out += len(frame.encode("utf-8"))
                        yield frame
                    yield "data: [DONE]\n\n"
                except Exception as exc:
                    status_code = getattr(exc, "status_code", 500)
                    finish_reason = "error"
                    error_code = getattr(exc, "code", None)
                    error_message = str(exc)
                    raise
                finally:
                    residency_manager.track_request_end(target_model)
                    dur_ms = (time.time() - start_t) * 1000.0
                    tps = round(token_count / (dur_ms / 1000.0), 2) if dur_ms > 0 and token_count > 0 else None
                    est_prompt_tokens = max(
                        1,
                        sum(len(str(m.content or "")) for m in request.messages) // 4,
                    )
                    await KeyManager.log_usage(
                        key.id,
                        "/v1/chat/completions",
                        dur_ms,
                        token_count,
                        status_code,
                        ttfb_ms=ttfb_ms,
                        model=target_model,
                        profile_id=key.profile_id,
                        key_name=key.name,
                        input_units=float(est_prompt_tokens),
                        output_units=float(token_count),
                        stage="LLM",
                        engine="llama.cpp",
                        streaming=True,
                        finish_reason=finish_reason,
                        queue_wait_ms=lease.queue_wait_ms,
                        prompt_tokens=est_prompt_tokens,
                        completion_tokens=int(token_count),
                        tokens_per_sec=tps,
                        bytes_out=bytes_out,
                        active_concurrency=lease.active_concurrency,
                        error_code=error_code,
                        error_message=error_message,
                    )

            return StreamingResponse(event_generator(), media_type="text/event-stream")

        try:
            resp = await llm_client.complete(request)
            usage_obj = getattr(resp, "usage", None)
            if usage_obj:
                prompt_tokens = getattr(usage_obj, "prompt_tokens", None)
                completion_tokens = getattr(usage_obj, "completion_tokens", None)
                token_count = float(getattr(usage_obj, "total_tokens", 0) or 0)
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
            gen_tokens = completion_tokens if completion_tokens is not None else token_count
            in_tokens = (
                prompt_tokens
                if prompt_tokens is not None
                else max(1, sum(len(str(m.content or "")) for m in request.messages) // 4)
            )
            tps = round(gen_tokens / (dur_ms / 1000.0), 2) if dur_ms > 0 and gen_tokens else None
            await KeyManager.log_usage(
                key.id,
                "/v1/chat/completions",
                dur_ms,
                token_count,
                status_code,
                model=target_model,
                profile_id=key.profile_id,
                key_name=key.name,
                input_units=float(in_tokens),
                output_units=float(gen_tokens),
                stage="LLM",
                engine="llama.cpp",
                streaming=False,
                finish_reason=finish_reason,
                queue_wait_ms=lease.queue_wait_ms,
                prompt_tokens=in_tokens,
                completion_tokens=int(gen_tokens),
                tokens_per_sec=tps,
                active_concurrency=lease.active_concurrency,
                error_code=error_code,
                error_message=error_message,
            )
