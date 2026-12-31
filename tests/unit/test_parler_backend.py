"""Unit tests for Indic Parler-TTS load-tts registration and start timeout (no GPU/download)."""

import argparse
import json
import time
from unittest.mock import MagicMock, patch

from tools.load_tts import cli
from tools.load_tts.inspector import PARLER_PYTHON_DEFAULT, resolve_pytorch_model


def test_resolve_parler_pytorch_model():
    match = resolve_pytorch_model("ai4bharat/indic-parler-tts")
    assert match is not None
    key, cfg = match
    assert key == "parler"
    assert cfg["backend"] == "parler"
    assert cfg["server_module"] == "tools.load_tts.backends.parler_server"
    assert cfg["python_executable"] == PARLER_PYTHON_DEFAULT
    assert cfg["sample_rate"] == 24000
    assert cfg["languages"] == ["ml", "en", "hi"]


def _capture_start_wait_timeout(tmp_path, monkeypatch, model_name: str, model_type: str, repo_id: str) -> float:
    monkeypatch.setattr(cli, "MODELS_ROOT", tmp_path)
    monkeypatch.setattr(cli, "REGISTRY_PATH", tmp_path / "registry.json")
    (tmp_path / "registry.json").write_text(
        json.dumps(
            {
                model_name: {
                    "repo_id": repo_id,
                    "hf_repo": repo_id,
                    "backend": "pytorch",
                    "model_type": model_type,
                    "port": None,
                    "pid": None,
                    "status": "stopped",
                }
            }
        ),
        encoding="utf-8",
    )

    fake_proc = MagicMock(pid=12345)
    fake_proc.poll.return_value = None
    deadlines = []

    class _FakeTime:
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            return self.now

        def sleep(self, _s):
            deadlines.append(self.now)
            self.now += 1000.0

    ft = _FakeTime()
    args = argparse.Namespace(name=model_name, port=8895, backend="auto", engine=None, wait_timeout=None)
    with patch.object(cli, "_ensure_torch_in_interpreter", return_value=True), \
         patch.object(cli.subprocess, "Popen", return_value=fake_proc), \
         patch.object(cli.time, "monotonic", side_effect=ft.monotonic), \
         patch.object(cli.time, "sleep", side_effect=ft.sleep), \
         patch.object(cli.urllib.request, "urlopen", side_effect=OSError("not ready")):
        rc = cli.cmd_start(args)

    assert rc == 1
    # cmd_start sets deadline = 1000.0 + wait_s and exits when monotonic() >= deadline;
    # capture wait_s directly by checking the first deadline check or patching time.monotonic
    return deadlines[0] if deadlines else 0.0


def test_parler_and_omnivoice_start_timeouts(tmp_path, monkeypatch):
    # Verify exact wait_s computed inside cmd_start for parler (420s) vs omnivoice (180s)
    recorded_timeouts = []

    def _run_with_timeout_probe(model_name: str, model_type: str, repo_id: str) -> float:
        monkeypatch.setattr(cli, "MODELS_ROOT", tmp_path)
        monkeypatch.setattr(cli, "REGISTRY_PATH", tmp_path / "registry.json")
        (tmp_path / "registry.json").write_text(
            json.dumps(
                {
                    model_name: {
                        "repo_id": repo_id,
                        "hf_repo": repo_id,
                        "backend": "pytorch",
                        "model_type": model_type,
                        "port": None,
                        "pid": None,
                        "status": "stopped",
                    }
                }
            ),
            encoding="utf-8",
        )
        fake_proc = MagicMock(pid=12345)
        fake_proc.poll.return_value = None
        ticks = [100.0, 100.0, 600.0]

        def _mono():
            return ticks.pop(0) if ticks else 600.0

        orig_float = float
        seen_wait = []

        # Intercept the printed timeout message on health failure:
        # "ERROR: Server failed health check within {int(wait_s)}s."
        args = argparse.Namespace(name=model_name, port=8895, backend="auto", engine=None, wait_timeout=None)
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch.object(cli, "_ensure_torch_in_interpreter", return_value=True), \
             patch.object(cli.subprocess, "Popen", return_value=fake_proc), \
             patch.object(cli.time, "monotonic", side_effect=_mono), \
             patch.object(cli.time, "sleep"), \
             patch.object(cli.urllib.request, "urlopen", side_effect=OSError("not ready")), \
             redirect_stdout(buf):
            rc = cli.cmd_start(args)
        assert rc == 1
        out = buf.getvalue()
        for token in ("within 420s", "within 180s"):
            if token in out:
                return float(token.split()[1][:-1])
        raise AssertionError(f"Unexpected output: {out}")

    assert _run_with_timeout_probe("indic-parler-tts", "parler", "ai4bharat/indic-parler-tts") == 420.0
    assert _run_with_timeout_probe("OmniVoice", "omnivoice", "k2-fsa/OmniVoice") == 180.0
