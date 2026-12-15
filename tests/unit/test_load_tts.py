"""Unit tests for tools.load_tts (inspector, CLI, and FastAPI server)."""

from pathlib import Path
from types import SimpleNamespace
import wave
import io

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from tools.load_tts import cli
from tools.load_tts.inspector import detect_type, parse_repo_id
from tools.load_tts import server as load_tts_server


def test_parse_repo_id_and_detect_type():
    assert parse_repo_id("https://huggingface.co/OpenVoiceOS/phoonnx-omnivoice") == "OpenVoiceOS/phoonnx-omnivoice"
    assert parse_repo_id("csukuangfj/vits-piper-en_US-lessac-medium") == "csukuangfj/vits-piper-en_US-lessac-medium"

    assert detect_type(["MODEL_CARD", "en_US-lessac-medium.onnx", "tokens.txt"]) == "piper"
    assert detect_type(["omnivoice_backbone.onnx", "omnivoice_decoder.onnx"]) == "omnivoice"
    assert detect_type(["kokoro-v1_0.onnx", "tokens.txt", "voices.bin"]) == "kokoro"
    assert detect_type(["vits-model.onnx", "tokens.txt"]) == "vits"
    assert detect_type(["matcha-icefall.onnx", "vocoder.onnx"]) == "matcha"
    assert detect_type(["cosyvoice.onnx"]) == "cosyvoice"
    assert detect_type(["README.md", "weights.bin"]) is None


def test_build_tts_config_ignores_hf_cache(tmp_path: Path):
    cache_espeak = tmp_path / ".cache" / "huggingface" / "download" / "espeak-ng-data"
    cache_espeak.mkdir(parents=True)
    real_espeak = tmp_path / "espeak-ng-data"
    real_espeak.mkdir()
    (tmp_path / "model.onnx").write_bytes(b"fake")
    (tmp_path / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    cfg = load_tts_server.build_tts_config(str(tmp_path), "piper")
    assert cfg.model.vits.data_dir == str(real_espeak)
    assert cfg.model.vits.model == str(tmp_path / "model.onnx")
    assert cfg.model.vits.tokens == str(tmp_path / "tokens.txt")


def test_cli_list_and_info(tmp_path: Path, monkeypatch, capsys):
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        '{"demo-piper": {"repo_id": "csukuangfj/demo-piper", "model_type": "piper", '
        '"model_dir": "models/tts/demo-piper", "languages": ["en"], "license": "MIT", '
        '"size_mb": 75.0, "port": null, "pid": null, "status": "stopped"}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "MODELS_ROOT", tmp_path)
    monkeypatch.setattr(cli, "REGISTRY_PATH", reg_path)

    assert cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "demo-piper" in out
    assert "piper" in out

    assert cli.main(["info", "demo-piper"]) == 0
    info_out = capsys.readouterr().out
    assert "https://huggingface.co/csukuangfj/demo-piper" in info_out


@pytest.mark.asyncio
async def test_server_endpoints(monkeypatch):
    class FakeTTS:
        sample_rate = 22050

        def generate(self, text: str, sid: int = 0, speed: float = 1.0):
            return SimpleNamespace(samples=np.zeros(2205, dtype=np.float32), sample_rate=22050)

    monkeypatch.setattr(load_tts_server, "tts", FakeTTS())
    monkeypatch.setattr(load_tts_server, "MODEL_NAME", "demo-piper")
    monkeypatch.setattr(load_tts_server, "MODEL_TYPE", "piper")
    monkeypatch.setattr(load_tts_server, "SAMPLE_RATE", 22050)

    transport = ASGITransport(app=load_tts_server.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json()["temporary"] is True

        v = await client.get("/v1/voices")
        assert v.status_code == 200
        assert v.json()["voices"][0]["id"] == "default"

        r_wav = await client.post("/v1/audio/speech", json={"input": "Hello world"})
        assert r_wav.status_code == 200
        assert r_wav.headers["content-type"] == "audio/wav"
        with wave.open(io.BytesIO(r_wav.content), "rb") as wf:
            assert wf.getframerate() == 22050
            assert wf.getnchannels() == 1

        r_pcm = await client.post(
            "/v1/audio/speech",
            json={"input": "Hello world", "response_format": "pcm"},
        )
        assert r_pcm.status_code == 200
        assert r_pcm.headers["content-type"] == "audio/pcm"
        assert len(r_pcm.content) == 2205 * 2
