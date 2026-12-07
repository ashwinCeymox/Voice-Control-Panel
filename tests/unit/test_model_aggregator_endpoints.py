"""Unit tests for developer-facing model/voice/capability endpoints."""

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.services import model_aggregator

AUTH_HEADER = {"xi-api-key": settings.ADMIN_API_KEY}


@pytest.mark.asyncio
async def test_models_stt_aggregates_with_graceful_fallback(monkeypatch):
    async def mock_bridge(timeout=1.5):
        return [
            {
                "id": "parakeet-cpp-realtime_eou_120m-v1",
                "backend": "parakeet-native",
                "type": "streaming",
                "cache_aware": True,
                "languages": ["en"],
                "endpoint": "ws:///v1/audio/transcriptions/stream",
                "available": True,
            }
        ]

    async def mock_sherpa(timeout=1.5):
        return []

    async def mock_registry():
        return [
            {
                "id": "whisper-base",
                "backend": "localai",
                "type": "batch",
                "cache_aware": False,
                "languages": ["en", "auto"],
                "endpoint": "POST /v1/audio/transcriptions",
                "available": True,
            }
        ]

    monkeypatch.setattr(model_aggregator, "_fetch_bridge_stt_models", mock_bridge)
    monkeypatch.setattr(model_aggregator, "_fetch_sherpa_stt_models", mock_sherpa)
    monkeypatch.setattr(model_aggregator, "_fetch_registry_stt_models", mock_registry)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/models/stt", headers=AUTH_HEADER)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 2
        ids = {m["id"] for m in body["models"]}
        assert "parakeet-cpp-realtime_eou_120m-v1" in ids
        assert "whisper-base" in ids


@pytest.mark.asyncio
async def test_capabilities_and_openapi_docs(monkeypatch):
    monkeypatch.setattr(
        model_aggregator,
        "list_stt_models",
        AsyncMock(
            return_value=[
                {
                    "id": "parakeet-cpp-realtime_eou_120m-v1",
                    "backend": "parakeet-native",
                    "type": "streaming",
                    "cache_aware": True,
                    "languages": ["en"],
                    "endpoint": "ws:///v1/audio/transcriptions/stream",
                    "available": True,
                }
            ]
        ),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        cap_resp = await client.get("/v1/capabilities", headers=AUTH_HEADER)
        assert cap_resp.status_code == 200
        cap = cap_resp.json()
        assert cap["stt"]["streaming"] is True
        assert cap["stt"]["batch"] is True
        assert cap["tts"]["default_voice"] == settings.LOCAL_TTS_VOICE_ID
        assert cap["supported_audio"] == {
            "input_format": "pcm_s16le",
            "sample_rate": 16000,
            "channels": 1,
        }

        schema = app.openapi()
        paths = schema["paths"]
        assert "/v1/models/stt" in paths
        assert "/v1/capabilities" in paths
        assert "/v1/voices" in paths
