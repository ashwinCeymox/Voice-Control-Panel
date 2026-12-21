"""Unit tests for Multi-Engine TTS (Phase 1-3): Kokoro, Pocket, Kitten, Qwen."""

import pytest
from unittest.mock import AsyncMock, patch
from httpx import ASGITransport, AsyncClient, Response

from app.core.config import settings
from app.main import app
from app.providers.localtts_client import LocalTTSClient, _tts_gates, get_tts_gate
from app.schemas.voice import Voice, VoiceSettings
from app.services.model_registry import model_registry

AUTH_HEADER = {"xi-api-key": settings.ADMIN_API_KEY}


@pytest.mark.asyncio
async def test_get_tts_gate_per_engine_concurrency():
    _tts_gates.clear()
    gate_kokoro = await get_tts_gate("kokoro")
    gate_pocket = await get_tts_gate("pocket")
    gate_kokoro_2 = await get_tts_gate("KOKORO")

    assert gate_kokoro is gate_kokoro_2
    assert gate_kokoro is not gate_pocket
    assert gate_kokoro._value == 1000
    assert gate_pocket._value == 1000


@pytest.mark.asyncio
async def test_tts_models_returns_all_discovered_engines(monkeypatch):
    monkeypatch.setattr(
        model_registry,
        "list_models",
        AsyncMock(
            return_value=[
                {"id": "kokoro", "display_name": "Kokoro", "task": "tts", "available": True},
                {"id": "pocket", "display_name": "Pocket TTS", "task": "tts", "available": True},
                {"id": "kitten", "display_name": "KittenTTS", "task": "tts", "available": True},
                {"id": "qwen", "display_name": "Qwen3-TTS", "task": "tts", "available": True},
            ]
        ),
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/tts/models", headers=AUTH_HEADER)
        assert resp.status_code == 200
        ids = [m["id"] for m in resp.json()["models"]]
        assert ids == ["kokoro", "pocket", "kitten", "qwen"]


@pytest.mark.asyncio
async def test_voices_endpoint_supports_non_kokoro_engine(monkeypatch):
    from app.api import tts as tts_api

    monkeypatch.setattr(model_registry, "probe_tts_engine", AsyncMock(return_value=(True, None)))
    list_mock = AsyncMock(
        return_value=[
            Voice(
                voice_id="pocket_en_1",
                name="Pocket English",
                category="female",
                settings=VoiceSettings(speed=1.0),
            )
        ]
    )
    monkeypatch.setattr(tts_api.tts_client, "list_voices", list_mock)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/voices?model_id=pocket", headers=AUTH_HEADER)
        assert resp.status_code == 200
        list_mock.assert_awaited_once_with(model_id="pocket")
        voices = resp.json()["voices"]
        assert len(voices) == 1
        assert voices[0]["voice_id"] == "pocket_en_1"
        assert voices[0]["engine"] == "pocket"
        assert voices[0]["backend"] == "pocket"


@pytest.mark.asyncio
async def test_tts_stream_defaults_to_kokoro_and_allows_other_engines(monkeypatch):
    from app.api import tts as tts_api

    monkeypatch.setattr(model_registry, "probe_tts_engine", AsyncMock(return_value=(True, None)))
    synth_mock = AsyncMock(return_value=b"\x00\x01" * 120)
    monkeypatch.setattr(tts_api.tts_client, "synthesize_http", synth_mock)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Omitted model_id -> defaults to settings.LOCAL_TTS_MODEL ("kokoro")
        r1 = await client.post(
            "/v1/text-to-speech/af_heart/stream",
            headers=AUTH_HEADER,
            json={"text": "Hello world"},
        )
        assert r1.status_code == 200
        assert synth_mock.call_args_list[-1].kwargs["model_id"] == "kokoro"

        # 2. Explicit model_id="pocket"
        r2 = await client.post(
            "/v1/text-to-speech/pocket_en_1/stream",
            headers=AUTH_HEADER,
            json={"text": "Hello pocket", "model_id": "pocket"},
        )
        assert r2.status_code == 200
        assert synth_mock.call_args_list[-1].kwargs["model_id"] == "pocket"

        # 3. Preview with ?model_id=qwen
        r3 = await client.post(
            "/v1/voices/qwen_v1/preview?model_id=qwen",
            headers=AUTH_HEADER,
        )
        assert r3.status_code == 200
        assert synth_mock.call_args_list[-1].kwargs["model_id"] == "qwen"


@pytest.mark.asyncio
async def test_localtts_client_list_voices_returns_empty_when_unreachable():
    LocalTTSClient._cached_voices = []
    client = LocalTTSClient(http_base_url="http://127.0.0.1:59999")
    voices = await client.list_voices(model_id="pocket")
    assert voices == []


@pytest.mark.asyncio
async def test_resolve_voice_fallback_and_caching(monkeypatch, caplog):
    from app.providers import localtts_client

    localtts_client._engine_voices_cache.clear()
    client = LocalTTSClient(http_base_url="http://127.0.0.1:8880")

    # 1. Kokoro bypasses lookup
    assert await client._resolve_voice("Ryan", "kokoro") == "Ryan"
    assert await client._resolve_voice("af_heart", None) == "af_heart"

    # 2. Kitten invalid voice falls back to first available & caches
    calls = 0

    class _MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            nonlocal calls
            calls += 1
            if "model_id=empty_eng" in url:
                return Response(200, json={"voices": []})
            return Response(
                200,
                json={"voices": [{"voice_id": "expr-voice-2-m"}, {"voice_id": "expr-voice-3-f"}]},
            )

    monkeypatch.setattr(localtts_client.httpx, "AsyncClient", _MockAsyncClient)
    with caplog.at_level("WARNING"):
        resolved = await client._resolve_voice("Ryan", "kitten")
    assert resolved == "expr-voice-2-m"
    assert "not available for engine 'kitten'" in caplog.text
    assert calls == 1

    # Valid voice uses cached list without another HTTP call
    assert await client._resolve_voice("expr-voice-3-f", "kitten") == "expr-voice-3-f"
    assert calls == 1

    # 3. Empty voice list falls back to "default"
    assert await client._resolve_voice("Ryan", "empty_eng") == "default"

    # 4. Unreachable local-tts passes original voice through
    localtts_client._engine_voices_cache.clear()
    unreachable = LocalTTSClient(http_base_url="http://127.0.0.1:59999")

    async def _raise_get(self, url):
        raise RuntimeError("connect error")

    class _FailingAsyncClient(_MockAsyncClient):
        get = _raise_get

    monkeypatch.setattr(localtts_client.httpx, "AsyncClient", _FailingAsyncClient)
    assert await unreachable._resolve_voice("Ryan", "pocket") == "Ryan"


@pytest.mark.asyncio
async def test_tts_models_include_languages_and_request_passes_language(monkeypatch):
    from app.services.model_registry import _resolve_tts_languages
    from tools.load_tts.backends import pytorch_server as ps
    import numpy as np

    assert _resolve_tts_languages("kokoro") == ["en-us", "en-gb"]
    assert "Sichuan_Dialect" in _resolve_tts_languages("qwen")
    assert len(_resolve_tts_languages("qwen")) == 13
    assert _resolve_tts_languages("pocket") == ["en", "fr", "de", "it", "es", "pt"]
    assert _resolve_tts_languages("kitten") == ["en"]

    monkeypatch.setattr(
        model_registry,
        "list_models",
        AsyncMock(
            return_value=[
                {"id": "kokoro", "display_name": "Kokoro", "languages": ["en-us", "en-gb"]},
                {"id": "kitten", "display_name": "Kitten", "languages": ["en"]},
                {"id": "loadtts:omnivoice", "display_name": "omnivoice (load-tts)", "languages": ["en", "ml", "hi", "arb"]},
            ]
        ),
    )
    monkeypatch.setattr(model_registry, "probe_tts_engine", AsyncMock(return_value=(True, None)))
    synth_mock = AsyncMock(return_value=b"\x00\x01" * 100)
    monkeypatch.setattr("app.api.tts.tts_client.synthesize_http", synth_mock)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_models = await client.get("/v1/tts/models", headers=AUTH_HEADER)
        assert r_models.status_code == 200
        mods = {m["id"]: m for m in r_models.json()["models"]}
        assert mods["kokoro"]["languages"] == ["en-us", "en-gb"]
        assert mods["kokoro"]["language_selectable"] is True
        assert mods["kitten"]["language_selectable"] is False
        assert mods["loadtts:omnivoice"]["languages"] == ["en", "ml", "hi", "arb"]

        # Backwards-compatible: no language sent -> language=None
        r_no_lang = await client.post(
            "/v1/text-to-speech/af_heart/stream",
            headers=AUTH_HEADER,
            json={"text": "Hello", "model_id": "kokoro"},
        )
        assert r_no_lang.status_code == 200
        assert synth_mock.call_args_list[-1].kwargs["language"] is None

        # Explicit language passed through
        r_lang = await client.post(
            "/v1/text-to-speech/auto/stream",
            headers=AUTH_HEADER,
            json={"text": "നമസ്കാരം", "model_id": "loadtts:omnivoice", "language": "ml"},
        )
        assert r_lang.status_code == 200
        assert synth_mock.call_args_list[-1].kwargs["language"] == "ml"

    # PyTorch OmniVoice server passes language to model.generate()
    seen_kwargs = []

    class FakeOmniLang:
        def generate(self, text, instruct=None, language=None):
            seen_kwargs.append({"text": text, "instruct": instruct, "language": language})
            return [np.zeros((1, 2400), dtype=np.float32)]

    ps.model = FakeOmniLang()
    async with AsyncClient(transport=ASGITransport(app=ps.app), base_url="http://test") as pclient:
        r_ml = await pclient.post(
            "/v1/audio/speech",
            json={"input": "നമസ്കാരം", "voice": "auto", "language": "ml", "response_format": "pcm"},
        )
        assert r_ml.status_code == 200
        assert seen_kwargs[-1]["language"] == "ml"
