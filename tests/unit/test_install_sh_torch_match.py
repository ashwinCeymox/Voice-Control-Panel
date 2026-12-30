"""Unit tests for scripts/lib/install.sh torchaudio version-matching logic."""

from pathlib import Path
import subprocess


def _run_install_sh_torch_match(tmp_path: Path, torch_ver: str, ta_ver: str, cuda_ver: str) -> str:
    """Invoke ensure_local_tts_torch_match from scripts/lib/install.sh with stubbed python & uv."""
    tts_dir = tmp_path / "local-tts"
    bin_dir = tts_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    uv_log = tmp_path / "uv_calls.log"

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
