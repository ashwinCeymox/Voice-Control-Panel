"""Unit tests for pod/engines.yaml, bootstrap_pod.py, and Part A install.sh torch/torchaudio matching."""

import os
from pathlib import Path
import subprocess
import sys
import http.server
import threading
from unittest.mock import MagicMock, patch

import pytest

from scripts.bootstrap_pod import (
    _find_local_tts_pid,
    _read_proc_environ,
    _restart_or_start_local_tts,
    _wait_for_health,
    apply_pod_cache_env,
    compute_torchaudio_install_spec,
    ensure_venv_torch_match,
    load_engines_manifest,
)


def test_manifest_parses_default_engines():
    manifest = load_engines_manifest()
    engines = manifest["engines"]
    assert "qwen" in engines
    assert "OmniVoice" in engines
    assert "maya2-native" in engines
    assert engines["qwen"]["port"] == 8880
    assert engines["maya2-native"]["venv"] == "/agent/maya2/.venv"
    assert "fastapi" in engines["maya2-native"]["extra_packages"]


def test_bootstrap_sys_path_and_dry_run_without_pythonpath(tmp_path):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    script = Path(__file__).resolve().parents[2] / "scripts" / "bootstrap_pod.py"
    res = subprocess.run(
        [sys.executable, str(script), "--dry-run"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "qwen" in res.stdout
    assert "OmniVoice" in res.stdout
    assert "maya2-native" in res.stdout

    res_skip = subprocess.run(
        [sys.executable, str(script), "--dry-run", "--skip-maya"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_skip.returncode == 0
    assert "maya2-native" not in res_skip.stdout


def test_compute_torchaudio_install_spec():
    base, args = compute_torchaudio_install_spec("2.10.0+cu128")
    assert base == "2.10.0"
    assert args == ["--no-deps", "--force-reinstall", "torchaudio==2.10.0", "--index-url", "https://download.pytorch.org/whl/cu128"]

    base_cpu, args_cpu = compute_torchaudio_install_spec("2.10.0", cuda_version="")
    assert base_cpu == "2.10.0"
    assert args_cpu == ["--no-deps", "--force-reinstall", "torchaudio==2.10.0", "--index-url", "https://download.pytorch.org/whl/cpu"]


def test_ensure_venv_torch_match_skip_and_fix(tmp_path):
    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")

    # 1) Already matched -> skips install
    with patch("scripts.bootstrap_pod.subprocess.run") as mock_run, \
         patch("scripts.bootstrap_pod._pip_install") as mock_pip:
        mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="2.10.0+cu128|2.10.0|2.10.0+cu128|2.10.0\n", stderr="")
        status, msg = ensure_venv_torch_match(fake_py)
    assert status == "ok"
    assert "2.10.0+cu128" in msg
    mock_pip.assert_not_called()

    # 2) Mismatched -> installs matching torchaudio
    with patch("scripts.bootstrap_pod.subprocess.run") as mock_run, \
         patch("scripts.bootstrap_pod._pip_install", return_value=(True, "ok")) as mock_pip:
        mock_run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout="2.10.0+cu128|2.10.0|2.11.0|2.11.0\n", stderr=""),
            subprocess.CompletedProcess([], 0, stdout="12.8\n", stderr=""),
        ]
        status, _ = ensure_venv_torch_match(fake_py)
    assert status == "fixed"
    mock_pip.assert_called_once_with(
        fake_py,
        ["--no-deps", "--force-reinstall", "torchaudio==2.10.0", "--index-url", "https://download.pytorch.org/whl/cu128"],
    )


def test_pod_cache_dir_env(monkeypatch, tmp_path):
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setenv("POD_CACHE_DIR", str(tmp_path / "cache"))
    root = apply_pod_cache_env()
    assert root == tmp_path / "cache"
    assert os.environ["HF_HOME"] == str(tmp_path / "cache" / "huggingface")


def _run_install_sh_torch_match(tmp_path: Path, torch_ver: str, ta_ver: str, cuda_ver: str) -> str:
    """Invoke ensure_local_tts_torch_match from scripts/lib/install.sh with stubbed python & uv."""
    tts_dir = tmp_path / "local-tts"
    bin_dir = tts_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    uv_log = tmp_path / "uv_calls.log"

    # Stub python inside local-tts/.venv/bin/python
    stub_py = bin_dir / "python"
    stub_py.write_text(
        f"""#!/usr/bin/env python3
import sys
code = sys.argv[2] if len(sys.argv) > 2 else ""
if "importlib.metadata" in code:
    t = "{torch_ver}"
    ta = "{ta_ver}"
    print(f"{{t}}|{{t.split('+',1)[0]}}|{{ta}}|{{ta.split('+',1)[0]}}")
elif "torch.version.cuda" in code:
    print("{cuda_ver}")
elif "import torch, torchaudio" in code:
    sys.exit(0)
""",
        encoding="utf-8",
    )
    stub_py.chmod(0o755)

    # Stub uv in a clean PATH directory
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    stub_uv = stub_bin / "uv"
    stub_uv.write_text(
        f"""#!/usr/bin/env bash
echo "$@" >> "{uv_log}"
exit 0
""",
        encoding="utf-8",
    )
    stub_uv.chmod(0o755)

    install_sh = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "install.sh"
    bash_cmd = (
        f'PATH="{stub_bin}:/usr/bin:/bin"; '
        'log_info(){ echo "$1"; }; log_ok(){ echo "$1"; }; log_warn(){ echo "$1"; }; log_err(){ echo "$1"; }; '
        f'HAS_NVIDIA_GPU=false; source "{install_sh}"; '
        f'ensure_local_tts_torch_match "{tts_dir}"'
    )
    res = subprocess.run(["bash", "-c", bash_cmd], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return uv_log.read_text(encoding="utf-8") if uv_log.is_file() else ""


def test_install_sh_torch_match_cases(tmp_path):
    # 1) Matched -> no uv install
    assert _run_install_sh_torch_match(tmp_path / "m", "2.10.0+cu128", "2.10.0+cu128", "12.8") == ""

    # 2) Mismatched CUDA -> installs torchaudio==2.10.0 from cu128
    calls_cuda = _run_install_sh_torch_match(tmp_path / "cu", "2.10.0+cu128", "2.11.0", "12.8")
    assert "pip install" in calls_cuda
    assert "--no-deps --reinstall-package torchaudio" in calls_cuda
    assert "https://download.pytorch.org/whl/cu128" in calls_cuda
    assert "torchaudio==2.10.0" in calls_cuda

    # 3) Mismatched CPU-only -> installs from cpu index
    calls_cpu = _run_install_sh_torch_match(tmp_path / "cpu", "2.10.0", "2.11.0", "None")
    assert "https://download.pytorch.org/whl/cpu" in calls_cpu
    assert "torchaudio==2.10.0" in calls_cpu


def _fake_local_tts_urlopen(req_or_url, timeout=None):
    import io
    import urllib.error

    url = req_or_url if isinstance(req_or_url, str) else req_or_url.full_url
    if url.endswith("/v1/models"):
        resp = MagicMock()
        resp.status = 200
        resp.read.return_value = b'{"models":[{"id":"kokoro"},{"id":"qwen"}]}'
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp
    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"Not Found"))


def test_wait_for_local_tts_uses_v1_models_not_health():
    with patch("scripts.bootstrap_pod.urllib.request.urlopen", side_effect=_fake_local_tts_urlopen):
        assert _wait_for_health(8880, timeout_s=1.0, path="/v1/models") is True
        assert _wait_for_health(8880, timeout_s=0.1, path="/health") is False


def test_find_local_tts_pid_uses_dot_run_and_validates_cmdline(tmp_path):
    run_dir = tmp_path / ".run"
    run_dir.mkdir()
    pid = os.getpid()
    (run_dir / "local-tts.pid").write_text(f"{pid}\n", encoding="utf-8")

    proc_root = tmp_path / "proc"
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True)

    # Non-local-tts cmdline must be rejected
    (pdir / "cmdline").write_bytes(b"/usr/bin/python3\x00app.py\x00")
    assert _find_local_tts_pid(port=8880, repo_root=tmp_path, proc_root=proc_root) is None

    # Valid local-tts cmdline is accepted
    (pdir / "cmdline").write_bytes(b"/agent/local-tts/.venv/bin/local-tts\x00server\x00--port\x008880\x00")
    assert _find_local_tts_pid(port=8880, repo_root=tmp_path, proc_root=proc_root) == pid


def test_never_launch_duplicate_local_tts_when_models_answers_without_pid(tmp_path):
    tts_root = tmp_path / "local-tts"
    with patch("scripts.bootstrap_pod.urllib.request.urlopen", side_effect=_fake_local_tts_urlopen), \
         patch("scripts.bootstrap_pod._find_local_tts_pid", return_value=None), \
         patch("scripts.bootstrap_pod.subprocess.Popen") as mock_popen:
        # No restart needed -> OK without launching
        assert _restart_or_start_local_tts(tts_root, 8880, restart_needed=False, repo_root=tmp_path) is True
        mock_popen.assert_not_called()

        # Restart needed but no PID -> FAIL without launching duplicate
        assert _restart_or_start_local_tts(tts_root, 8880, restart_needed=True, repo_root=tmp_path) is False
        mock_popen.assert_not_called()


def test_restart_local_tts_preserves_proc_environ_and_writes_dot_run_pid(tmp_path):
    tts_root = tmp_path / "local-tts"
    tts_root.mkdir()
    fake_pid = 999999
    proc_root = tmp_path / "proc"
    pdir = proc_root / str(fake_pid)
    pdir.mkdir(parents=True)
    (pdir / "cmdline").write_bytes(b"/agent/local-tts/.venv/bin/local-tts\x00server\x00--port\x008880\x00")
    (pdir / "environ").write_bytes(
        b"LD_LIBRARY_PATH=/usr/local/cuda/lib64\x00"
        b"PHONEMIZER_ESPEAK_LIBRARY=/usr/lib/x86_64-linux-gnu/libespeak-ng.so.1\x00"
        b"HF_HUB_ENABLE_HF_TRANSFER=1\x00"
    )
    run_dir = tmp_path / ".run"
    run_dir.mkdir()
    (run_dir / "local-tts.pid").write_text(f"{fake_pid}\n", encoding="utf-8")

    env_read = _read_proc_environ(fake_pid, proc_root=proc_root)
    assert env_read is not None
    assert env_read["LD_LIBRARY_PATH"] == "/usr/local/cuda/lib64"
    assert env_read["PHONEMIZER_ESPEAK_LIBRARY"] == "/usr/lib/x86_64-linux-gnu/libespeak-ng.so.1"
    assert env_read["HF_HUB_ENABLE_HF_TRANSFER"] == "1"

    fake_proc = MagicMock(pid=424242)
    kill_calls = []

    def _fake_kill(pid, sig):
        kill_calls.append((pid, sig))
        if sig == 0 and any(s != 0 for _, s in kill_calls):
            raise ProcessLookupError()

    with patch("scripts.bootstrap_pod.urllib.request.urlopen", side_effect=_fake_local_tts_urlopen), \
         patch("scripts.bootstrap_pod.os.kill", side_effect=_fake_kill), \
         patch("scripts.bootstrap_pod.subprocess.Popen", return_value=fake_proc) as mock_popen:
        ok = _restart_or_start_local_tts(
            tts_root, 8880, restart_needed=True, repo_root=tmp_path, proc_root=proc_root
        )

    assert ok is True
    mock_popen.assert_called_once()
    _, popen_kwargs = mock_popen.call_args
    assert popen_kwargs["env"]["LD_LIBRARY_PATH"] == "/usr/local/cuda/lib64"
    assert popen_kwargs["env"]["PHONEMIZER_ESPEAK_LIBRARY"] == "/usr/lib/x86_64-linux-gnu/libespeak-ng.so.1"
    assert popen_kwargs["env"]["HF_HUB_ENABLE_HF_TRANSFER"] == "1"
    assert (run_dir / "local-tts.pid").read_text(encoding="utf-8").strip() == "424242"
