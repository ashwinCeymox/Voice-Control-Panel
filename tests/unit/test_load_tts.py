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


@pytest.mark.asyncio
async def test_omnivoice_engine_switching_prewarm_and_health(monkeypatch):
    import types
    import sys
    from tools.load_tts.inspector import OMNIVOICE_FORK_COMMIT, resolve_omnivoice_engine
    from tools.load_tts.backends import pytorch_server as ps

    # 1. Engine source resolution
    monkeypatch.delenv("OMNIVOICE_ENGINE", raising=False)
    assert resolve_omnivoice_engine() == ("pypi", "omnivoice")
    monkeypatch.setenv("OMNIVOICE_ENGINE", "fork")
    key, spec = resolve_omnivoice_engine()
    assert key == "fork"
    assert OMNIVOICE_FORK_COMMIT in spec

    # 2. Symbol-based _detect_installed_omnivoice_source and _ensure_package switching
    monkeypatch.setattr(ps, "_detect_installed_omnivoice_source", lambda: "pypi")
    pip_calls = []

    def fake_run(cmd, **kwargs):
        pip_calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="No broken requirements found.", stderr="")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    # Matching source skips pip
    ps._ensure_package("omnivoice", "omnivoice", engine_source="pypi")
    assert pip_calls == []

    # Switching to fork invokes --no-deps --force-reinstall + pip check
    ps._ensure_package("omnivoice", "omnivoice", engine_source="fork")
    assert any("--no-deps" in c and "--force-reinstall" in c for c in pip_calls)
    assert any(c[-2:] == ["pip", "check"] for c in pip_calls)

    # 3. Flex-attention fallback in _load_model
    calls = []

    class FakeOmniVoice:
        @staticmethod
        def from_pretrained(repo, device_map=None, dtype=None, **kwargs):
            calls.append(kwargs)
            if "attn_implementation" not in kwargs:
                raise RuntimeError("flex_attention unsupported on this GPU")
            return SimpleNamespace(config=SimpleNamespace(_attn_implementation=kwargs["attn_implementation"]))

    fake_torch = types.ModuleType("torch")
    fake_torch.float32 = "float32"
    fake_torch.float16 = "float16"
    fake_torch.bfloat16 = "bfloat16"
    fake_torch.cuda = SimpleNamespace(is_available=lambda: False, is_bf16_supported=lambda: False)
    fake_torch.backends = SimpleNamespace(
        cuda=SimpleNamespace(matmul=SimpleNamespace(allow_tf32=False)),
        cudnn=SimpleNamespace(allow_tf32=False, benchmark=False),
    )
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    fake_ov_mod = types.ModuleType("omnivoice")
    fake_ov_mod.OmniVoice = FakeOmniVoice
    monkeypatch.setitem(sys.modules, "omnivoice", fake_ov_mod)
    ps._load_model("k2-fsa/OmniVoice", "omnivoice", engine_source="fork")
    assert calls[0] == {}
    assert calls[1] == {"attn_implementation": "sdpa"}
    assert ps.ATTN_IMPL == "sdpa"

    # 4. Prewarm and /health readiness
    class FakeGen:
        def generate(self, text, instruct=None, language=None):
            return [np.zeros((1, 2400), dtype=np.float32)]

    ps.model = FakeGen()
    ps._model_ready = False
    ps.ENGINE_SOURCE = "fork"

    transport = ASGITransport(app=ps.app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        h_warm = await client.get("/health")
        assert h_warm.status_code == 503
        assert h_warm.json()["ready"] is False

        ps._prewarm_model()
        ps._model_ready = True

        h_ok = await client.get("/health")
        assert h_ok.status_code == 200
        assert h_ok.json()["ready"] is True
        assert h_ok.json()["engine_source"] == "fork"
        assert h_ok.json()["attn_implementation"] == "sdpa"
