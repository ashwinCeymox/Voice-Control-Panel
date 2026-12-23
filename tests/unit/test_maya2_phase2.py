"""Unit tests for Maya 2 Phase 2 integration: interpreter, routing, streaming, 4xx passthrough, voice_bank."""

import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.security import ApiKeyRecord
from app.main import app
from app.providers.localtts_client import LocalTTSClient
from tools.load_tts.cli import _ensure_torch_in_interpreter
from tools.load_tts.inspector import resolve_pytorch_model
from tools.load_tts.voice_bank import list_bank_profiles, resolve_profile_dir


def _fake_tts_key():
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


def _write_dummy_wav(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"\x00\x00" * 2400)


def test_maya2_pytorch_model_registry_and_missing_interpreter(tmp_path, capsys):
    match = resolve_pytorch_model("maya-research/maya2-native")
    assert match is not None
    key, cfg = match
    assert key == "maya2"
    assert cfg["backend"] == "maya2"
    assert cfg["server_module"] == "tools.load_tts.backends.maya2_server"
    assert "ml" in cfg["languages"] and "hi" in cfg["languages"]

    match_short = resolve_pytorch_model("maya2-native")
    assert match_short is not None and match_short[0] == "maya2"

    missing_py = str(tmp_path / "nonexistent" / "python")
    ok = _ensure_torch_in_interpreter(missing_py, "scripts/setup_maya2_spike.sh")
    assert ok is False
    out = capsys.readouterr().out
    assert "scripts/setup_maya2_spike.sh" in out


def test_language_routing_and_explicit_override():
    s = Settings()
    assert s.resolve_tts_engine(None, "ml") == "loadtts:maya2-native"
    assert s.resolve_tts_engine("default", "hi-IN") == "loadtts:maya2-native"
    assert s.resolve_tts_engine("", "en") == "loadtts:maya2-native"
    assert s.resolve_tts_engine(None, "ar") == "loadtts:OmniVoice"
    # Explicit model_id always wins
    assert s.resolve_tts_engine("kokoro", "ml") == "kokoro"
    assert s.resolve_tts_engine("loadtts:OmniVoice", "ml") == "loadtts:OmniVoice"


def test_voice_bank_discovers_repo_and_local_with_local_override(tmp_path):
    repo_bank = tmp_path / "voice_bank"
    local_bank = tmp_path / "models" / "tts" / "voices"

    _write_dummy_wav(repo_bank / "female_young_adult" / "ref.wav")
    (repo_bank / "female_young_adult" / "ref.txt").write_text("Hello repo", encoding="utf-8")
    (repo_bank / "female_young_adult" / "meta.json").write_text(
        json.dumps({"name": "Repo Female", "gender": "female", "source": "designed"}),
        encoding="utf-8",
    )

    _write_dummy_wav(local_bank / "female_young_adult" / "ref.wav")
    (local_bank / "female_young_adult" / "ref.txt").write_text("Hello local", encoding="utf-8")
    (local_bank / "female_young_adult" / "meta.json").write_text(
        json.dumps({"name": "Local Override", "gender": "female", "source": "designed"}),
        encoding="utf-8",
    )

    profiles = list_bank_profiles(voices_root=local_bank, repo_root=repo_bank)
    assert len(profiles) == 1
    assert profiles[0]["name"] == "Local Override"
    resolved = resolve_profile_dir("female_young_adult", voices_root=local_bank, repo_root=repo_bank)
    assert resolved == local_bank / "female_young_adult"


@pytest.mark.asyncio
async def test_stream_synthesis_ws_uses_loadtts_port(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg_dir = tmp_path / "models" / "tts"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.json").write_text(
        json.dumps({"maya2-native": {"status": "running", "port": 8891}}),
        encoding="utf-8",
    )

    captured_urls = []

    class _FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send(self, msg):
            pass

        def __aiter__(self):
            async def _gen():
                import base64
                yield json.dumps({"audio": base64.b64encode(b"\x01\x02\x03\x04").decode(), "isFinal": False})
                yield json.dumps({"audio": None, "isFinal": True})

            return _gen()

    def _fake_connect(url, *args, **kwargs):
        captured_urls.append(url)
        return _FakeWS()

    async def _text_gen():
        yield "Hello world."

    client = LocalTTSClient(ws_base_url="ws://127.0.0.1:8880")
    with patch("app.providers.localtts_client.websockets.connect", side_effect=_fake_connect):
        chunks = [
            c
            async for c in client.stream_synthesis_ws(
                _text_gen(), voice_id="Ahana", model_id="loadtts:maya2-native", language="ml"
            )
        ]

    assert chunks == [b"\x01\x02\x03\x04"]
    assert captured_urls == ["ws://127.0.0.1:8891/v1/text-to-speech/Ahana/stream-input?language=ml"]


def test_loadtts_4xx_passthrough_not_converted_to_502(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg_dir = tmp_path / "models" / "tts"
    reg_dir.mkdir(parents=True)
    (reg_dir / "registry.json").write_text(
        json.dumps({"maya2-native": {"status": "running", "port": 8891}}),
        encoding="utf-8",
    )

    fake_lease = SimpleNamespace(queue_wait_ms=0.0, active_concurrency=1)
    fake_limiter_cm = AsyncMock()
    fake_limiter_cm.__aenter__ = AsyncMock(return_value=fake_lease)
    fake_limiter_cm.__aexit__ = AsyncMock(return_value=False)

    fake_resp = MagicMock()
    fake_resp.status_code = 400
    fake_resp.aread = AsyncMock(return_value=json.dumps({"detail": "Unknown voice 'Nope'"}).encode())

    fake_stream_ctx = AsyncMock()
    fake_stream_ctx.__aenter__ = AsyncMock(return_value=fake_resp)
    fake_stream_ctx.__aexit__ = AsyncMock(return_value=False)

    fake_http_client = MagicMock()
    fake_http_client.stream = MagicMock(return_value=fake_stream_ctx)
    fake_http_client.aclose = AsyncMock()

    with patch("app.core.security.get_authenticated_key", new=AsyncMock(return_value=_fake_tts_key())), \
         patch("app.api.tts.model_registry.probe_tts_engine", new=AsyncMock(return_value=(True, None))), \
         patch("app.api.tts.tts_limiter.acquire", return_value=fake_limiter_cm), \
         patch("app.providers.localtts_client.httpx.AsyncClient", return_value=fake_http_client), \
         patch("app.api.tts.KeyManager.log_usage", new=AsyncMock()):
        client = TestClient(app)
        resp = client.post(
            "/v1/text-to-speech/Nope/stream",
            json={"text": "Hello", "model_id": "loadtts:maya2-native", "language": "en"},
        )

    assert resp.status_code == 400
    assert "Unknown voice" in resp.text
