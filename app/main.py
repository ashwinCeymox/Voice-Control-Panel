"""FastAPI application entry point and lifespan coordinator."""

import uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from app.api.chat import router as chat_router
from app.api.health import router as health_router
from app.api.models import router as models_router
from app.api.transcriptions import router as transcriptions_router
from app.api.tts import router as tts_router
from app.api.voice import router as voice_router
from app.api.system import system_router
from app.api.gallery import gallery_router
from app.api.agents import agents_router
from app.api.admin_keys import router as admin_keys_router
from app.api.admin_profiles import router as admin_profiles_router
from app.api.admin_usage import router as admin_usage_router
from app.api.metrics import router as metrics_router
from app.api.stream_stt import router as stream_stt_router
from app.api.admin_auth import router as panel_auth_router
from app.api.api_testing import router as api_testing_router
from app.core.config import settings
from app.core.errors import AppError, app_error_handler
from app.core.logging import setup_logging
from app.services.metrics import metrics_collector
from app.storage.database import init_db
import asyncio
import logging
from pathlib import Path
import httpx

logger = logging.getLogger("voice_agent.startup")


async def _prewarm_models():
    """Background task to pre-warm default STT and LLM models on server startup."""
    await asyncio.sleep(1.0)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{settings.LOCALAI_BASE_URL}/readyz")
            if resp.status_code != 200:
                return
    except Exception:
        return

    logger.info("Pre-warming LocalAI STT and LLM models in background...")
    # Pre-warm STT
    try:
        sample_audio = (
            Path(__file__).resolve().parent.parent
            / "tests"
            / "fixtures"
            / "sample_utterance.wav"
        )
        if sample_audio.exists():
            from app.services.voice_orchestrator import orchestrator

            await orchestrator.stt.transcribe(
                audio_bytes=sample_audio.read_bytes(),
                filename="sample.wav",
                content_type="audio/wav",
                model=settings.LOCALAI_STT_MODEL,
            )
            logger.info(
                "LocalAI STT model '%s' pre-warmed successfully",
                settings.LOCALAI_STT_MODEL,
            )
    except Exception as e:
        logger.debug("STT prewarm skipped or failed: %s", e)

    # Pre-warm LLM
    try:
        from app.schemas.chat import ChatCompletionRequest, ChatMessage
        from app.services.voice_orchestrator import orchestrator

        await orchestrator.llm.complete(
            ChatCompletionRequest(
                model=settings.LOCALAI_LLM_MODEL,
                messages=[ChatMessage(role="user", content="hi")],
                max_tokens=2,
            )
        )
        logger.info(
            "LocalAI LLM model '%s' pre-warmed successfully", settings.LOCALAI_LLM_MODEL
        )
    except Exception as e:
        logger.debug("LLM prewarm skipped or failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    setup_logging()
    from app.core.capacity import query_gpu_vram, resolve_runtime_capacity
    from app.core.limits import llm_limiter, stream_limiter, stt_limiter, tts_limiter
    from app.providers.localtts_client import configure_tts_gate

    vram_info = query_gpu_vram(use_cache=False)
    cap = resolve_runtime_capacity(vram_info)
    configure_tts_gate(cap["tts_gate_size"])

    logger.info("========================================")
    logger.info("  CONCURRENCY: Uncapped (auto-configured)")
    logger.info("========================================")
    if vram_info:
        logger.info("  Detected VRAM: %s MB (%s)", vram_info["total_mb"], vram_info["gpu_name"])
        logger.info("  Free VRAM after model load: %s MB (Used: %s MB, Util: %s%%)", vram_info["free_mb"], vram_info["used_mb"], vram_info["utilization_pct"])
        logger.info("  LLM parallel slots: %d (%s)", cap["parallel_slots"], cap["parallel_slots_source"])
        logger.info("  TTS concurrent slots: %s", "uncapped" if cap["tts_gate_size"] is None else cap["tts_gate_size"])
        logger.info("  STT bridge streams: %s", "uncapped" if cap["bridge_admitted_streams"] > 1_000_000 else cap["bridge_admitted_streams"])
        logger.info("  Backend limiter: %s", "uncapped" if cap["backend_cap"] is None else cap["backend_cap"])
        logger.info("  Hardware limit estimate: ~%d concurrent LLM inferences (informational only — no software cap enforced)", cap["parallel_slots"])
        if int(vram_info["free_mb"]) < 2000:
            logger.warning("LOW VRAM: only %sMB free — concurrent sessions may OOM", vram_info["free_mb"])
    else:
        logger.warning(
            "No NVIDIA GPU detected (MPS/CPU mode). All limits uncapped but "
            "8GB shared memory may cause OOM under heavy concurrent load."
        )
        logger.info("  LLM parallel slots: %d (%s)", cap["parallel_slots"], cap["parallel_slots_source"])
        logger.info("  TTS concurrent slots: %s", "uncapped" if cap["tts_gate_size"] is None else cap["tts_gate_size"])
        logger.info("  STT bridge streams: %s", "uncapped" if cap["bridge_admitted_streams"] > 1_000_000 else cap["bridge_admitted_streams"])
        logger.info("  Backend limiter: %s", "uncapped" if cap["backend_cap"] is None else cap["backend_cap"])
    logger.info("========================================")
    env = settings.ENVIRONMENT.lower()
    if env not in ("development", "staging", "production"):
        raise RuntimeError(
            f"Invalid ENVIRONMENT '{settings.ENVIRONMENT}'. Allowed values: development, staging, production."
        )
    if env in ("production", "staging") or settings.GATEWAY_HOST not in ("127.0.0.1", "localhost"):
        import secrets
        if (
            settings.ADMIN_API_KEY == "dev-voice-key-12345"
            or not settings.ADMIN_API_KEY
            or "change-me" in settings.ADMIN_API_KEY
        ):
            settings.ADMIN_API_KEY = f"va_live_{secrets.token_urlsafe(24)}"
            logger.info("Auto-configured high-entropy ADMIN_API_KEY for host %s", settings.GATEWAY_HOST)
        if "dev-secret-key" in settings.API_KEY_HASH_SECRET or "generate-a-32-byte" in settings.API_KEY_HASH_SECRET:
            settings.API_KEY_HASH_SECRET = secrets.token_hex(32)
            logger.info("Auto-configured high-entropy API_KEY_HASH_SECRET for host %s", settings.GATEWAY_HOST)
        if "*" in (settings.CORS_ALLOWED_ORIGINS or []):
            settings.CORS_ALLOWED_ORIGINS = [
                o for o in settings.CORS_ALLOWED_ORIGINS if o != "*"
            ]
    await init_db()
    from app.services.admin_auth import AdminAuthService

    await AdminAuthService.seed_admin_user()
    try:
        from app.services.model_manifest import model_manifest

        await model_manifest.sync_manifest()
        from app.services.residency_manager import residency_manager

        await residency_manager.initialize()
    except Exception as e:
        logger.warning("Initial models manifest/residency sync failed: %s", e)

    try:
        from app.services.model_validator import model_validator

        val_results = await model_validator.validate_all_models()
        invalid = [r for r in val_results if not r.valid]
        logger.info(
            "Startup model lifecycle validation: %d checked, %d valid, %d invalid",
            len(val_results),
            len(val_results) - len(invalid),
            len(invalid),
        )
        for r in invalid:
            logger.warning("Model '%s' failed startup validation: %s", r.model_id, r.errors)
    except Exception as e:
        logger.warning("Startup model validation failed: %s", e)
    from app.services.hygiene_manager import hygiene_manager

    hygiene_manager.start()
    asyncio.create_task(_prewarm_models())
    yield
    # Shutdown
    hygiene_manager.stop()


app = FastAPI(
    title="Self-Hosted Voice AI Gateway",
    description="ElevenLabs-style Voice API with LocalAI (LLM/STT) and local-tts (TTS).",
    version="0.1.0",
    docs_url="/docs" if settings.ENABLE_DOCS else None,
    redoc_url="/redoc" if settings.ENABLE_DOCS else None,
    openapi_url="/openapi.json" if settings.ENABLE_DOCS else None,
    lifespan=lifespan,
)

# CORS middleware with restricted origins and credential safety (H2)
cors_origins = settings.CORS_ALLOWED_ORIGINS or [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]
cors_allow_credentials = False if "*" in cors_origins else True

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=r"https://.*\.proxy\.runpod\.net",
    allow_credentials=cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request_id = str(uuid.uuid4())[:8]
    request.state.request_id = f"req-{request_id}"
    response = await call_next(request)
    response.headers["x-request-id"] = request.state.request_id
    try:
        if request.url.path not in ("/health/live", "/health/ready", "/metrics"):
            metrics_collector.inc_request(request.url.path, response.status_code)
    except Exception:
        pass
    return response


# Register custom error handler
app.add_exception_handler(AppError, app_error_handler)

# Register routers
app.include_router(health_router)
app.include_router(transcriptions_router)
app.include_router(chat_router)
app.include_router(tts_router)
app.include_router(models_router)
app.include_router(voice_router)
app.include_router(system_router)
app.include_router(gallery_router)
app.include_router(agents_router)
app.include_router(admin_keys_router)
app.include_router(admin_profiles_router)
app.include_router(admin_usage_router)
app.include_router(stream_stt_router)
app.include_router(metrics_router)
app.include_router(panel_auth_router)
app.include_router(api_testing_router)

# Mount Control Panel static SPA (supports single-port / single-origin RunPod & Hetzner deployment)
frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
assets_dir = frontend_dist / "assets"
assets_dir.mkdir(parents=True, exist_ok=True)

from starlette.staticfiles import StaticFiles
from starlette.responses import FileResponse, RedirectResponse, HTMLResponse, JSONResponse

app.mount(
    "/voicecontrolpanel/assets",
    StaticFiles(directory=str(assets_dir)),
    name="controlpanel_assets",
)


@app.api_route("/voicecontrolpanel", methods=["GET", "HEAD"])
@app.api_route("/voicecontrolpanel/", methods=["GET", "HEAD"])
async def serve_controlpanel_root():
    index_file = frontend_dist / "index.html"
    if index_file.is_file():
        return FileResponse(
            index_file,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return HTMLResponse(
        """<!DOCTYPE html>
<html>
<head><title>Voice Control Panel - Initializing</title><meta http-equiv="refresh" content="5"></head>
<body style="font-family:sans-serif;background:#0f172a;color:#f8fafc;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;">
<div style="text-align:center;max-width:520px;padding:2.5rem;background:#1e293b;border-radius:12px;box-shadow:0 10px 25px rgba(0,0,0,0.5);border:1px solid #334155;">
<h2 style="color:#38bdf8;margin-top:0;">🎙️ Voice Control Panel</h2>
<p style="color:#94a3b8;line-height:1.6;">Frontend production build is initializing or not yet compiled.<br/>This page will refresh automatically in 5 seconds...</p>
<p style="font-size:0.85rem;color:#64748b;margin-bottom:0;">To compile manually: <code style="color:#f1f5f9;background:#0f172a;padding:2px 6px;border-radius:4px;">cd frontend && npm run build</code></p>
</div>
</body>
</html>""",
        status_code=503,
    )


@app.api_route("/voicecontrolpanel/{full_path:path}", methods=["GET", "HEAD"])
async def serve_controlpanel(full_path: str = ""):
    target = frontend_dist / full_path
    if full_path and target.is_file():
        return FileResponse(target)
    index_file = frontend_dist / "index.html"
    if index_file.is_file():
        return FileResponse(
            index_file,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return JSONResponse(
        {"error": "Resource not found or frontend still building"}, status_code=404
    )


@app.api_route("/", methods=["GET", "HEAD"])
async def root(request: Request):
    if settings.SERVE_FRONTEND:
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            return RedirectResponse(url="/voicecontrolpanel", status_code=307)
    return {
        "app": "Self-Hosted Voice AI Platform",
        "status": "online",
        "docs": "/docs",
        "panel": "/voicecontrolpanel",
    }
