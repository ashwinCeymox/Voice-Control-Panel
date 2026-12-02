"""Unit tests for gateway -> LocalAI auth headers."""

from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from app.api.gallery import _localai_headers
from app.core.config import get_localai_headers, settings


def test_localai_headers_prefers_localai_api_key():
    with (
        patch.object(settings, "LOCALAI_API_KEY", "localai-explicit-key"),
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
    ):
        assert get_localai_headers() == {"Authorization": "Bearer localai-explicit-key"}
        assert _localai_headers() == {"Authorization": "Bearer localai-explicit-key"}


def test_localai_headers_falls_back_to_admin_api_key():
    with (
        patch.object(settings, "LOCALAI_API_KEY", None),
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
    ):
        headers = _localai_headers()
        assert headers == {"Authorization": "Bearer admin-shared-key"}

    with (
        patch.object(settings, "LOCALAI_API_KEY", ""),
        patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
    ):
        headers = _localai_headers()
        assert headers == {"Authorization": "Bearer admin-shared-key"}


def test_localai_headers_empty_when_no_keys():
    with (
        patch.object(settings, "LOCALAI_API_KEY", None),
        patch.object(settings, "ADMIN_API_KEY", None),
    ):
        assert _localai_headers() == {}


def test_gallery_models_passes_localai_headers():
    from app.core.security import ApiKeyRecord, require_admin_key
    from app.main import app

    fake_admin = ApiKeyRecord(
        id="admin-test",
        name="admin",
        role="admin",
        scopes=["admin", "stt", "llm", "tts"],
        rpm_limit=100,
        max_concurrent=10,
        monthly_token_quota=0,
        monthly_audio_seconds_quota=0,
        allowed_models=["*"],
        profile_id=None,
        created_at=0.0,
    )
    app.dependency_overrides[require_admin_key] = lambda: fake_admin

    captured_headers = []

    async def fake_get(url, headers=None, **kwargs):
        captured_headers.append((url, headers))
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = []
        return resp

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.side_effect = fake_get

    try:
        with (
            patch.object(settings, "LOCALAI_API_KEY", None),
            patch.object(settings, "ADMIN_API_KEY", "admin-shared-key"),
            patch("app.api.gallery.httpx.AsyncClient", return_value=mock_client),
        ):
            client = TestClient(app)
            response = client.get(
                "/v1/gallery/models",
                headers={"Authorization": "Bearer admin-shared-key"},
            )
            assert response.status_code != 401
            assert response.status_code == 200
            assert any(
                h == {"Authorization": "Bearer admin-shared-key"}
                for _, h in captured_headers
            )
    finally:
        app.dependency_overrides.pop(require_admin_key, None)
