"""Health checks, provider status, and WebSocket ticket generation."""

import sys
import httpx
from fastapi import APIRouter, Depends
from app.core.config import settings
from app.core.security import (
    ApiKeyRecord,
    create_websocket_ticket,
    get_authenticated_key,
    require_api_key,
)
from app.schemas.voice import TicketResponse

router = APIRouter(tags=["Health & System"])


@router.get("/health/live")
async def health_live():
    return {"status": "live"}


@router.get("/health/capacity")
async def health_capacity(user: str = Depends(require_api_key)):
    """Return runtime TTS gate, STT bridge, backend limiter, and VRAM capacity metrics."""
    from app.core.capacity import query_gpu_vram, resolve_runtime_capacity
    from app.core.limits import (
        llm_limiter,
        stream_limiter,
        stt_limiter,
        tts_limiter,
        voice_limiter,
    )
    from app.providers.localtts_client import TTS_ENGINE_CONCURRENCY
    from app.services.metrics import metrics_collector

    vram_info = query_gpu_vram()
    cap = resolve_runtime_capacity(vram_info)
    tts_stats = {"mode": "per_engine", "default_cap": 1000, "engines": dict(TTS_ENGINE_CONCURRENCY)}

    llm_stats = llm_limiter.stats()
    all_limiters = (stt_limiter, llm_limiter, tts_limiter, stream_limiter, voice_limiter)
    active_requests = sum(lim.stats()["active_requests"] for lim in all_limiters)
    limiter_cap = stt_limiter.stats()["cap"]

    bridge_active = 0
    bridge_admitted = cap["bridge_admitted_streams"]
    try:
        async with httpx.AsyncClient(timeout=1.0) as client:
            br = await client.get(f"{settings.STREAMING_BRIDGE_URL.rstrip('/')}/health")
            if br.status_code == 200:
                bjson = br.json()
                bridge_active = int(bjson.get("active_streams", 0))
                if bjson.get("admitted_streams") is not None:
                    bridge_admitted = bjson["admitted_streams"]
    except Exception:
        pass

    current_active_interviews = max(
        bridge_active,
        metrics_collector._active_streams.get("voice", 0),
        metrics_collector._active_streams.get("stt", 0),
    )

    return {
        "llm": {
            "parallel_slots": cap["parallel_slots"],
            "parallel_slots_source": cap["parallel_slots_source"],
            "active_inferences": llm_stats["active_requests"],
            "queued": llm_stats["queued"],
        },
        "tts_gate": tts_stats,
        "stt_bridge": {
            "cap": "uncapped" if bridge_admitted > 1_000_000 else bridge_admitted,
            "active_streams": bridge_active,
        },
        "backend_limiter": {
            "cap": "uncapped" if limiter_cap is None else limiter_cap,
            "active_requests": active_requests,
        },
        "vram": {
            "total_mb": vram_info["total_mb"] if vram_info else None,
            "used_mb": vram_info["used_mb"] if vram_info else None,
            "free_mb": vram_info["free_mb"] if vram_info else None,
        },
        "estimated_capacity": {
            "concurrent_interviews_possible": cap["estimated_interviews"],
            "current_active": current_active_interviews,
        },
    }


@router.get("/health/ready")
async def health_ready(user: str = Depends(require_api_key)):
    localai_ok = False
    localtts_ok = False
    streaming_stt_ok = False
    streaming_info = {}

    async with httpx.AsyncClient(timeout=2.5) as client:
        try:
            # Probe LocalAI via standard models endpoint, healthz liveness, or readyz probe
            r = await client.get(f"{settings.LOCALAI_BASE_URL}/v1/models")
            if r.status_code in [200, 401, 404]:
                localai_ok = True
            else:
                r2 = await client.get(f"{settings.LOCALAI_BASE_URL}/healthz")
                if r2.status_code in [200, 404]:
                    localai_ok = True
                else:
                    r3 = await client.get(f"{settings.LOCALAI_BASE_URL}/readyz")
                    if r3.status_code in [200, 404, 503]:
                        localai_ok = True
        except Exception:
            localai_ok = False

        try:
            r = await client.get(f"{settings.LOCAL_TTS_HTTP_BASE_URL}/v1/models")
            if r.status_code == 200:
                localtts_ok = True
        except Exception:
            localtts_ok = False

        if settings.STT_STREAM_ENABLED:
            try:
                r = await client.get(f"{settings.STREAMING_STT_URL}/health")
                if r.status_code == 200:
                    streaming_stt_ok = True
                    streaming_info = r.json()
            except Exception:
                streaming_stt_ok = False

        streaming_bridge_ok = False
        streaming_bridge_info = {}
        from app.services.streaming_bridge_client import native_service_enabled
        native_on = native_service_enabled()
        if native_on:
            try:
                bridge_health_url = f"{settings.STREAMING_BRIDGE_URL.rstrip('/')}/health"
                r = await client.get(bridge_health_url)
                if r.status_code == 200:
                    streaming_bridge_ok = True
                    streaming_bridge_info = r.json()
            except Exception:
                streaming_bridge_ok = False

    is_linux = sys.platform.startswith("linux")
    if is_linux:
        # On Linux/Cloud, localtts (Apple MLX) is in standby; gateway is ready when localai and stt are operational
        status = "ready" if (localai_ok and (streaming_stt_ok or not settings.STT_STREAM_ENABLED)) else "degraded"
    else:
        status = "ready" if (localai_ok and localtts_ok) else "degraded"

    providers = {
        "localai": {
            "reachable": localai_ok,
        },
        "localtts": {
            "reachable": localtts_ok,
        },
        "streaming_stt": {
            "reachable": streaming_stt_ok,
            "status": "ready" if streaming_stt_ok else "offline",
            "model": streaming_info.get(
                "model", settings.STREAMING_STT_DEFAULT_MODEL
            ),
        },
    }

    if native_on:
        providers["streaming_bridge"] = {
            "reachable": streaming_bridge_ok,
            "status": "ready" if streaming_bridge_ok else "offline",
            "port": settings.STREAMING_BRIDGE_PORT,
            "active_streams": streaming_bridge_info.get("active_streams", 0),
            "max_streams": streaming_bridge_info.get(
                "max_streams", settings.STREAMING_BRIDGE_MAX_STREAMS
            ),
        }

    return {
        "status": status,
        "providers": providers,
        "streaming_stt": {
            "status": "ready" if streaming_stt_ok else "offline",
            "reachable": streaming_stt_ok,
            "model": streaming_info.get("model", settings.STREAMING_STT_DEFAULT_MODEL),
        },
    }


@router.get("/v1/providers")
async def get_providers(user: str = Depends(require_api_key)):
    return {
        "localai": {
            "configured": True,
            "default_llm_model": settings.LOCALAI_LLM_MODEL,
            "default_stt_model": settings.LOCALAI_STT_MODEL,
        },
        "localtts": {
            "configured": True,
            "default_model": settings.LOCAL_TTS_MODEL,
            "default_voice_id": settings.LOCAL_TTS_VOICE_ID,
        },
    }


@router.post("/v1/auth/ticket", response_model=TicketResponse)
async def get_websocket_ticket(
    key_record: ApiKeyRecord = Depends(get_authenticated_key),
):
    user_label = key_record.name or key_record.role
    ticket = create_websocket_ticket(user_label, key_record=key_record)
    return TicketResponse(ticket=ticket, expires_in=60)
