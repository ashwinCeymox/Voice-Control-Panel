"""Unit tests for fresh-pod bootstrap, torchaudio matching, _ensure_package, and D1 detection."""

import importlib
import sys
from types import SimpleNamespace

from scripts.bootstrap_pod import parse_torch_version
from scripts.diagnose_qwen import build_torchaudio_fix_cmd, is_torchaudio_import_failure
from tools.load_tts import cli
from tools.load_tts.backends import pytorch_server as ps


def test_parse_torch_version_and_fix_cmd():
    assert parse_torch_version("2.10.0+cu128") == ("2.10.0", "cu128")
    assert parse_torch_version("2.8.0+cu129") == ("2.8.0", "cu129")
    assert parse_torch_version("2.6.0") == ("2.6.0", "")

    cmd = build_torchaudio_fix_cmd("/agent/local-tts/.venv/bin/pip", "2.10.0+cu128")
    assert "--no-deps --force-reinstall torchaudio==2.10.0" in cmd
    assert "--index-url https://download.pytorch.org/whl/cu128" in cmd


def test_d1_torchaudio_import_failure_detection():
    ta_err = "OSError: Could not load this library: /agent/local-tts/.venv/lib/python3.13/site-packages/torchaudio/lib/libtorchaudio.abi3.so"
    missing_err = "ModuleNotFoundError: No module named 'qwen_tts'"
    assert is_torchaudio_import_failure(ta_err) is True
    assert is_torchaudio_import_failure(missing_err) is False


def test_case_insensitive_registry_lookup():
    reg = {"OmniVoice": {"port": 8890, "status": "stopped"}}
    key, entry = cli._lookup_registry_entry(reg, "omnivoice")
    assert key == "OmniVoice"
    assert entry is not None and entry["port"] == 8890
    assert cli._lookup_registry_entry(reg, "missing") == (None, None)


def test_inspector_imports_without_huggingface_hub(monkeypatch):
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    sys.modules.pop("tools.load_tts.inspector", None)
    mod = importlib.import_module("tools.load_tts.inspector")
    assert "omnivoice" in mod.PYTORCH_MODELS


def test_ensure_package_first_install_vs_switch(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="No broken requirements found.", stderr="")

    monkeypatch.setattr(ps.subprocess, "run", fake_run)

    # 1. First install (installed is None): installs with deps + constraints protecting torch
    cfile = tmp_path / "constraints.txt"
    cfile.write_text("torch==2.10.0+cu128\n", encoding="utf-8")
    monkeypatch.setattr(ps, "_detect_installed_omnivoice_source", lambda: None)
    monkeypatch.setattr(ps, "_build_torch_constraints", lambda: cfile)
    ps._ensure_package("omnivoice", "omnivoice", engine_source="pypi")
    install_cmd = calls[0]
    assert "-c" in install_cmd
    assert "--no-deps" not in install_cmd

    # 2. Switch to fork (installed is 'pypi'): --no-deps --force-reinstall + inflect pysbd
    calls.clear()
    monkeypatch.setattr(ps, "_detect_installed_omnivoice_source", lambda: "pypi")
    ps._ensure_package("omnivoice", "omnivoice", engine_source="fork")
    assert any("--no-deps" in c and "--force-reinstall" in c for c in calls)
    assert any("inflect" in c and "pysbd" in c and "--no-deps" in c for c in calls)
