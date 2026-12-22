"""Unit tests for /v1/models float size_mb, load-tts runtime, and voice fallback visibility."""

import json
import logging
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.security import require_api_key, require_scope
from app.providers import localtts_client as ltc_mod
from app.providers.localtts_client import LocalTTSClient
from app.services.key_manager import ApiKeyRecord
from app.services.model_registry import ModelRegistryService


def _fake_api_key():
    return ApiKeyRecord(
        id="key-test",
        name="test-key",
        role="caller",
        prefix="va_test",
        scopes=["tts", "stt", "llm"],
        profile_id=None,
        max_concurrent=10,
        created_at=0.0,
    )


def test_list_models_accepts_float_size_mb_and_skips_malformed(caplog):
    app.dependency_overrides[require_api_key] = lambda: "test-user"
    try:
        fake_entries = [
            {
                "id": "loadtts:OmniVoice",
                "display_name": "OmniVoice (load-tts)",
                "task": "tts",
                "kind": None,
                "engine": "load-tts",
                "runtime": "pytorch",
                "backend": "pytorch",
                "size_mb": 3116.1,
                "available": True,
                "installed": True,
            },
            {
                "id": "bad-model",
                "task": "tts",
                "size_mb": "not-a-float",
            },
        ]
        with patch("app.api.models.model_registry.list_models", new=AsyncMock(return_value=fake_entries)):
            client = TestClient(app)
            with caplog.at_level(logging.WARNING):
                resp = client.get("/v1/models?task=tts&available=true")

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["data"]) == 1
        assert body["data"][0]["id"] == "loadtts:OmniVoice"
        assert body["data"][0]["size_mb"] == pytest.approx(3116.1)
        assert body["data"][0]["runtime"] == "pytorch"
        assert any("bad-model" in rec.message for rec in caplog.records)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_loadtts_registry_sets_pytorch_runtime(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg_dir = tmp_path / "models" / "tts"
    reg_dir.mkdir(parents=True)
    reg_file = reg_dir / "registry.json"
    reg_file.write_text(
        json.dumps(
            {
                "OmniVoice": {
                    "status": "running",
                    "port": 8890,
                    "pid": os.getpid(),
                    "backend": "pytorch",
                    "model_type": "omnivoice",
                    "size_mb": 3116.1,
                    "languages": ["en", "ml"],
                },
                "PiperEn": {
                    "status": "running",
                    "port": 8891,
                    "pid": os.getpid(),
                    "backend": "onnx",
                    "model_type": "piper",
                    "size_mb": 64.0,
                },
            }
        ),
        encoding="utf-8",
    )

    svc = ModelRegistryService()
    with patch("app.services.model_registry.httpx.AsyncClient") as mock_client_cls:
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"models": []}
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        models = await svc.scan_local_tts_models()

    by_id = {m["id"]: m for m in models}
    assert by_id["loadtts:OmniVoice"]["runtime"] == "pytorch"
    assert by_id["loadtts:OmniVoice"]["size_mb"] == pytest.approx(3116.1)
    assert by_id["loadtts:PiperEn"]["runtime"] == "sherpa-onnx"


@pytest.mark.asyncio
async def test_resolve_voice_refreshes_cache_once_before_fallback(caplog):
    ltc_mod._engine_voices_cache.clear()
    ltc_mod._engine_voices_cache["qwen"] = (["ryan", "vivian"], time.monotonic())

    client = LocalTTSClient(http_base_url="http://127.0.0.1:8880")

    # 1) Cache miss triggers one refresh; refreshed list contains 'aiden' -> no fallback
    with patch.object(
        client,
        "_fetch_engine_voices",
        new=AsyncMock(return_value=["ryan", "vivian", "aiden"]),
    ) as mock_fetch:
        voice, fallback = await client._resolve_voice("aiden", "qwen")
        assert mock_fetch.await_count == 1
        assert voice == "aiden"
        assert fallback is None

    # 2) Still missing after refresh -> logs warning and returns fallback voice
    ltc_mod._engine_voices_cache["qwen"] = (["ryan", "vivian"], time.monotonic())
    with patch.object(
        client,
        "_fetch_engine_voices",
        new=AsyncMock(return_value=["ryan", "vivian"]),
    ) as mock_fetch, caplog.at_level(logging.WARNING):
        voice, fallback = await client._resolve_voice("unknown_voice", "qwen")
        assert mock_fetch.await_count == 1
        assert voice == "ryan"
        assert fallback == "ryan"
        assert any("unknown_voice" in rec.message and "ryan" in rec.message for rec in caplog.records)


def test_tts_http_sets_voice_fallback_header():
    fake_lease = SimpleNamespace(queue_wait_ms=0.0, active_concurrency=1)
    fake_limiter_cm = AsyncMock()
    fake_limiter_cm.__aenter__ = AsyncMock(return_value=fake_lease)
    fake_limiter_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("app.core.security.get_authenticated_key", new=AsyncMock(return_value=_fake_api_key())), \
         patch("app.api.tts.model_registry.probe_tts_engine", new=AsyncMock(return_value=(True, None))), \
         patch("app.api.tts.tts_limiter.acquire", return_value=fake_limiter_cm), \
         patch("app.api.tts.tts_client.synthesize_http_with_meta", new=AsyncMock(return_value=(b"\x00\x01" * 100, "ryan"))), \
         patch("app.api.tts.KeyManager.log_usage", new=AsyncMock()):
        client = TestClient(app)
        resp = client.post(
            "/v1/text-to-speech/nonexistent_voice/stream",
            json={"text": "Hello", "model_id": "qwen"},
        )

    assert resp.status_code == 200
    assert resp.headers.get("x-voice-fallback") == "ryan"
