"""Unit tests for live-branch TTS guards (no Maya/OmniVoice routing, language validation)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import ApiKeyRecord
from app.main import app


def _fake_tts_key():
    return ApiKeyRecord(
        id="key-live",
        name="live-test-key",
        role="caller",
        prefix="va_live",
        scopes=["tts"],
        profile_id=None,
        max_concurrent=5,
        created_at=0.0,
    )


def test_live_tts_language_engine_disabled_by_default():
    s = Settings()
    assert s.TTS_LANGUAGE_ENGINE == {}
    assert s.resolve_tts_engine(None, "ml") == "kokoro"
    assert s.resolve_tts_engine(None, "ar") == "kokoro"
    assert s.resolve_tts_engine("qwen", "en") == "qwen"


def test_live_explicit_loadtts_returns_400():
    with patch("app.core.security.get_authenticated_key", new=AsyncMock(return_value=_fake_tts_key())):
        client = TestClient(app)
        resp = client.post(
            "/v1/text-to-speech/Ahana/stream",
            json={"text": "Hello", "model_id": "loadtts:maya2-native", "language": "ml"},
        )
    assert resp.status_code == 400
    assert "not installed" in resp.text.lower()


def test_live_unsupported_language_returns_400_and_supported_succeeds():
    fake_lease = SimpleNamespace(queue_wait_ms=0.0, active_concurrency=1)
    fake_limiter_cm = AsyncMock()
    fake_limiter_cm.__aenter__ = AsyncMock(return_value=fake_lease)
    fake_limiter_cm.__aexit__ = AsyncMock(return_value=False)

    with patch("app.core.security.get_authenticated_key", new=AsyncMock(return_value=_fake_tts_key())), \
         patch("app.api.tts.model_registry.probe_tts_engine", new=AsyncMock(return_value=(True, None))), \
         patch("app.api.tts.tts_limiter.acquire", return_value=fake_limiter_cm), \
         patch("app.api.tts.tts_client.synthesize_http_with_meta", new=AsyncMock(return_value=(b"\x00\x01" * 50, None))), \
         patch("app.api.tts.KeyManager.log_usage", new=AsyncMock()):
        client = TestClient(app)

        # Unsupported language for kokoro -> 400 naming engine and language
        bad_resp = client.post(
            "/v1/text-to-speech/af_heart/stream",
            json={"text": "Hello", "model_id": "kokoro", "language": "ml"},
        )
        assert bad_resp.status_code == 400
        assert "kokoro" in bad_resp.text.lower()
        assert "ml" in bad_resp.text.lower()

        # Unsupported language for qwen -> 400
        bad_qwen = client.post(
            "/v1/text-to-speech/ryan/stream",
            json={"text": "Hello", "model_id": "qwen", "language": "ar"},
        )
        assert bad_qwen.status_code == 400
        assert "qwen" in bad_qwen.text.lower()
        assert "ar" in bad_qwen.text.lower()

        # Supported language -> 200
        ok_resp = client.post(
            "/v1/text-to-speech/af_heart/stream",
            json={"text": "Hello", "model_id": "kokoro", "language": "en"},
        )
        assert ok_resp.status_code == 200
