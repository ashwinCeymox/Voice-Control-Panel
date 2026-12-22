"""Unified Model Registry REST Endpoints."""

import logging
import traceback
from typing import Optional, Dict, Any
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

logger = logging.getLogger(__name__)

from app.core.security import require_api_key, require_admin_key
from app.services.key_manager import ApiKeyRecord
from app.schemas.voice import ModelInfo, ModelListResponse
from app.services.model_registry import model_registry
from app.services.model_manifest import model_manifest

router = APIRouter(prefix="/v1", tags=["Models"])


class ClassificationOverrideRequest(BaseModel):
    task: str
    kind: Optional[str] = None
    display_name: Optional[str] = None


@router.get("/models", response_model=ModelListResponse)
async def list_models(
    task: Optional[str] = Query(None, description="Filter by task: llm, stt, tts, vad, embedding"),
    kind: Optional[str] = Query(None, description="Filter by kind: batch, streaming"),
    installed: Optional[bool] = Query(None, description="Filter by installed status"),
    available: Optional[bool] = Query(None, description="Filter by availability"),
    backend: Optional[str] = Query(None, description="Filter by backend engine (e.g. parakeet-cpp, sherpa-onnx, whisper, nemo-speech-cpp)"),
    streaming_mode: Optional[str] = Query(None, description="Filter by streaming_mode: native, none"),
    user: str = Depends(require_api_key),
):
    """List registered models with optional capability filtering."""
    try:
        registered = await model_registry.list_models(
            task=task,
            kind=kind,
            installed=installed,
            available=available,
            backend=backend,
            streaming_mode=streaming_mode,
            include_unclassified=False,
        )

        # Enrich cache-aware parakeet-cpp STT models with native streaming metadata when bridge is ready
        bridge_ready: Optional[bool] = None
        for m in registered:
            if m.get("task") == "stt" and m.get("streaming_mode") != "native":
                from app.services.streaming_bridge_client import (
                    is_native_parakeet_eligible,
                    native_service_enabled,
                    resolve_stt_streaming_metadata,
                )

                if is_native_parakeet_eligible(m.get("id")):
                    meta = resolve_stt_streaming_metadata(
                        m["id"],
                        engine=m.get("engine"),
                        runtime=m.get("runtime"),
                    )
                    if meta.get("streaming_mode") != "native" and native_service_enabled():
                        if bridge_ready is None:
                            bridge_ready = False
                            try:
                                import httpx
                                from app.core.config import settings

                                b_url = getattr(settings, "STREAMING_BRIDGE_URL", "http://127.0.0.1:8089").rstrip("/")
                                async with httpx.AsyncClient(timeout=1.0) as client:
                                    hr = await client.get(f"{b_url}/health")
                                    if hr.status_code == 200 and (hr.json().get("engine") or {}).get("ready"):
                                        bridge_ready = True
                            except Exception:
                                bridge_ready = False
                        if bridge_ready:
                            meta = {
                                "transports": ["batch_http", "ws_stream_native"],
                                "streaming_mode": "native",
                                "streaming_backend": "parakeet_native",
                            }
                    if meta.get("streaming_mode") == "native":
                        m["streaming_mode"] = "native"
                        m["streaming_backend"] = meta.get("streaming_backend")
                        m["transports"] = meta.get("transports", ["batch_http", "ws_stream_native"])
                        m["kind"] = "streaming"

        data = []
        valid_models = []
        for m in registered:
            try:
                info = ModelInfo(
                    id=m["id"],
                    name=m.get("display_name") or m["id"],
                    display_name=m.get("display_name"),
                    owned_by=m.get("engine", "local"),
                    type=m.get("task"),
                    task=m.get("task"),
                    kind=m.get("kind"),
                    engine=m.get("engine"),
                    runtime=m.get("runtime"),
                    backend=m.get("backend") or m.get("runtime"),
                    available=m.get("available", True),
                    unavailable_reason=m.get("unavailable_reason"),
                    installed=m.get("installed", True),
                    install_status=m.get("install_status", "installed"),
                    size_mb=m.get("size_mb", 0),
                    streaming_mode=m.get("streaming_mode", "none"),
                    streaming_backend=m.get("streaming_backend"),
                    transports=m.get("transports", []),
                )
                data.append(info)
                valid_models.append(m)
            except Exception as entry_err:
                logger.warning(
                    "Skipping malformed model entry '%s' in /v1/models: %s",
                    m.get("id", "<unknown>"),
                    entry_err,
                )

        return {
            "object": "list",
            "data": data,
            "models": valid_models,
        }
    except Exception as e:
        logger.error("Error in /v1/models: %s", e)
        logger.error(traceback.format_exc())
        print(f"ERROR in /v1/models: {e}", flush=True)
        traceback.print_exc()
        raise


@router.get("/models/stt", summary="List all STT models")
async def list_stt_models_endpoint(
    user: str = Depends(require_api_key),
) -> Dict[str, Any]:
    """List available speech-to-text models aggregated across Parakeet, Sherpa-ONNX, and LocalAI."""
    from app.services.model_aggregator import list_stt_models

    models = await list_stt_models()
    return {"models": models, "total": len(models)}


@router.get("/capabilities", summary="Get platform capabilities")
async def get_capabilities_endpoint(
    user: str = Depends(require_api_key),
) -> Dict[str, Any]:
    """Return platform STT, TTS, audio format, and endpoint capabilities."""
    from app.services.model_aggregator import get_capabilities

    return await get_capabilities()


@router.get("/admin/models")
async def list_admin_models(
    admin: ApiKeyRecord = Depends(require_admin_key),
) -> Dict[str, Any]:
    """Admin full registry view including unclassified and unavailable models with reasons."""
    all_models = await model_registry.list_models(include_unclassified=True)
    return {
        "total": len(all_models),
        "models": all_models,
    }


@router.patch("/admin/models/{id:path}/classification")
@router.patch("/admin/models/{id}/classification")
@router.patch("/models/{id:path}/classification")
@router.patch("/models/{id}/classification")
async def override_model_classification(
    id: str,
    payload: ClassificationOverrideRequest,
    admin: ApiKeyRecord = Depends(require_admin_key),
):
    """Override classification (task, kind, display_name) for a model."""
    res = await model_registry.set_override(
        model_id=id,
        task=payload.task,
        kind=payload.kind,
        display_name=payload.display_name,
    )
    await model_manifest.update_model_classification(
        model_id=id,
        task=payload.task,
        kind=payload.kind,
        display_name=payload.display_name,
    )
    model_registry.invalidate_cache()
    return {"status": "updated", "override": res}


@router.post("/admin/models/rescan")
@router.post("/models/reload")
async def rescan_models(
    admin: ApiKeyRecord = Depends(require_admin_key),
):
    """Trigger active rescan of model metadata and engine availability checks."""
    model_registry.invalidate_cache()
    from app.services.model_manifest import model_manifest

    await model_manifest.sync_manifest()
    models = await model_registry.list_models(include_unclassified=True)
    return {
        "status": "rescanned",
        "total": len(models),
        "models": models,
    }


@router.get("/models/{model_id:path}/validate")
async def validate_installed_model(
    model_id: str,
    admin: ApiKeyRecord = Depends(require_admin_key),
):
    """Run Phase 2 post-install validation on an installed model."""
    from app.services.model_validator import model_validator

    result = await model_validator.validate_post_install(model_id)
    return result.to_dict()
