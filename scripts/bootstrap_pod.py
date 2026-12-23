#!/usr/bin/env python3
"""Idempotent fresh-pod bootstrap for Qwen (local-tts) and OmniVoice (load-tts).

Run on the pod using system Python (which has CUDA torch):
    /usr/bin/python3 scripts/bootstrap_pod.py

Does NOT start/stop services, kill processes by port, or touch LocalAI.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

REGISTRY_PATH = Path("models/tts/registry.json")


def parse_torch_version(torch_ver: str) -> Tuple[str, str]:
    raw = (torch_ver or "").strip()
    if "+" in raw:
        base, tag = raw.split("+", 1)
        return base.strip(), tag.strip()
    return raw, ""


def _pip_install(python_exe: Path, args: List[str], use_uv_fallback: bool = True) -> Tuple[bool, str]:
    """Install packages into python_exe using pip or `uv pip --python`."""
    pip_bin = python_exe.parent / "pip"
    if pip_bin.is_file():
        cmd = [str(pip_bin), "install", *args]
    else:
        cmd = [str(python_exe), "-m", "pip", "install", "--break-system-packages", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 and "--break-system-packages" in cmd and "no such option" in (res.stderr or "").lower():
        cmd.remove("--break-system-packages")
        res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0:
        return True, (res.stdout or "").strip()

    if use_uv_fallback and shutil.which("uv"):
        uv_cmd = ["uv", "pip", "install", "--python", str(python_exe), *args]
        uv_res = subprocess.run(uv_cmd, capture_output=True, text=True)
        if uv_res.returncode == 0:
            return True, (uv_res.stdout or "").strip()
        return False, (uv_res.stderr or uv_res.stdout or "").strip()

    return False, (res.stderr or res.stdout or "").strip()


def _load_registry(path: Path = REGISTRY_PATH) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_registry(reg: Dict[str, Dict[str, Any]], path: Path = REGISTRY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(reg, indent=2) + "\n", encoding="utf-8")


def _find_omnivoice_key(reg: Dict[str, Dict[str, Any]]) -> Optional[str]:
    for key, entry in reg.items():
        mtype = str(entry.get("model_type") or "").lower()
        repo = str(entry.get("hf_repo") or entry.get("repo_id") or "").lower()
        if key.strip().lower() == "omnivoice" or "omnivoice" in repo or mtype == "omnivoice":
            return key
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Idempotent fresh-pod bootstrap for Qwen and OmniVoice")
    parser.parse_args()
    local_tts_root = Path(os.environ.get("LOCAL_TTS_ROOT", "/agent/local-tts"))
    venv_python = local_tts_root / ".venv" / "bin" / "python"
    models_py = local_tts_root / "src" / "local_tts" / "server" / "models.py"

    failed = False
    needs_local_tts_restart = False

    # 1. System Python huggingface_hub for load-tts
    try:
        import huggingface_hub  # noqa: F401

        print("[OK]    Step 1: huggingface_hub available in current Python")
    except ImportError:
        ok, out = _pip_install(Path(sys.executable), ["huggingface_hub>=0.20.0"])
        if ok:
            print("[FIXED] Step 1: installed huggingface_hub>=0.20.0 in current Python")
        else:
            print(f"[FAIL]  Step 1: failed to install huggingface_hub: {out}")
            failed = True

    # 2. local-tts venv: torchaudio matching torch + qwen_tts
    if not venv_python.is_file():
        print(f"[FAIL]  Step 2: local-tts venv Python missing at {venv_python}")
        failed = True
    else:
        r_ta = subprocess.run(
            [str(venv_python), "-c", "import torch, torchaudio; print(torch.__version__, torchaudio.__version__)"],
            capture_output=True,
            text=True,
        )
        ta_needs_fix = r_ta.returncode != 0
        if r_ta.returncode == 0:
            parts = (r_ta.stdout or "").strip().split()
            if len(parts) >= 2 and parts[0] != parts[1]:
                ta_needs_fix = True

        if ta_needs_fix:
            r_tv = subprocess.run(
                [str(venv_python), "-c", "import torch; print(torch.__version__)"],
                capture_output=True,
                text=True,
            )
            if r_tv.returncode != 0:
                print(f"[FAIL]  Step 2a: could not read torch.__version__ in {venv_python}")
                failed = True
            else:
                tv = (r_tv.stdout or "").strip()
                base, cu_tag = parse_torch_version(tv)
                pip_args = ["--no-deps", "--force-reinstall", f"torchaudio=={base}"]
                if cu_tag:
                    pip_args.extend(["--index-url", f"https://download.pytorch.org/whl/{cu_tag}"])
                ok, out = _pip_install(venv_python, pip_args)
                if ok:
                    print(f"[FIXED] Step 2a: installed torchaudio=={base} ({cu_tag or 'default'}) in local-tts venv")
                    needs_local_tts_restart = True
                else:
                    print(f"[FAIL]  Step 2a: failed to install matching torchaudio: {out}")
                    failed = True
        else:
            print(f"[OK]    Step 2a: torchaudio matches torch in local-tts venv ({(r_ta.stdout or '').strip()})")

        r_qw = subprocess.run([str(venv_python), "-c", "import qwen_tts"], capture_output=True, text=True)
        if r_qw.returncode == 0:
            print("[OK]    Step 2b: qwen_tts importable in local-tts venv")
        else:
            ok, out = _pip_install(venv_python, ["qwen_tts"])
            if ok:
                print("[FIXED] Step 2b: installed qwen_tts in local-tts venv")
                needs_local_tts_restart = True
            else:
                print(f"[FAIL]  Step 2b: failed to install qwen_tts: {out}")
                failed = True

        r_ver = subprocess.run(
            [str(venv_python), "-c", "import torchaudio, qwen_tts"],
            capture_output=True,
            text=True,
        )
        if r_ver.returncode == 0:
            print("[OK]    Step 2c: verified `import torchaudio, qwen_tts` in local-tts venv")
        else:
            print(f"[FAIL]  Step 2c: verification `import torchaudio, qwen_tts` failed: {(r_ver.stderr or '').strip()}")
            failed = True

    # 3. Patch local-tts models.py if model_id defaults to "kokoro"
    if not models_py.is_file():
        print(f"[FAIL]  Step 3: missing {models_py}")
        failed = True
    else:
        src = models_py.read_text(encoding="utf-8", errors="replace")
        if re.search(r"model_id\s*:\s*str\s*=\s*[\"']kokoro[\"']", src):
            pulled = False
            if (local_tts_root / ".git").is_dir():
                r_pull = subprocess.run(
                    ["git", "-C", str(local_tts_root), "pull", "--ff-only"],
                    capture_output=True,
                    text=True,
                )
                if r_pull.returncode == 0:
                    src = models_py.read_text(encoding="utf-8", errors="replace")
                    if not re.search(r"model_id\s*:\s*str\s*=\s*[\"']kokoro[\"']", src):
                        pulled = True
                        print(f"[FIXED] Step 3: updated {local_tts_root} via git pull")
                        needs_local_tts_restart = True
            if not pulled:
                backup = models_py.with_suffix(".py.bak")
                if not backup.exists():
                    shutil.copy2(models_py, backup)
                patched = re.sub(
                    r'(model_id\s*:\s*str)\s*=\s*["\']kokoro["\']',
                    r"\1",
                    src,
                )
                models_py.write_text(patched, encoding="utf-8")
                print(f"[FIXED] Step 3: patched {models_py} (backup at {backup})")
                needs_local_tts_restart = True
        else:
            print("[OK]    Step 3: local-tts models.py already requires explicit model_id")

    # 4. OmniVoice registered
    reg = _load_registry()
    ov_key = _find_omnivoice_key(reg)
    if ov_key:
        print(f"[OK]    Step 4: OmniVoice already registered as {ov_key!r}")
    else:
        print("[INFO]  Step 4: Downloading and registering OmniVoice (~3 GB)...")
        r_add = subprocess.run(
            [sys.executable, "-m", "tools.load_tts", "add", "k2-fsa/OmniVoice", "--backend", "pytorch", "-y"],
            check=False,
        )
        if r_add.returncode == 0:
            reg = _load_registry()
            ov_key = _find_omnivoice_key(reg)
            print(f"[FIXED] Step 4: registered OmniVoice as {ov_key!r}")
        else:
            print("[FAIL]  Step 4: `tools.load_tts add k2-fsa/OmniVoice` failed")
            failed = True

    # 5. OmniVoice engine_source == pypi
    if ov_key and ov_key in reg:
        if reg[ov_key].get("engine_source") == "pypi":
            print("[OK]    Step 5: OmniVoice engine_source is 'pypi'")
        else:
            reg[ov_key]["engine_source"] = "pypi"
            _save_registry(reg)
            print(f"[FIXED] Step 5: set OmniVoice ({ov_key!r}) engine_source to 'pypi'")

    # 5b. Validate persistent voice_bank/ + local models/tts/voices/
    from tools.load_tts.voice_bank import list_bank_profiles

    profiles = list_bank_profiles()
    recorded_in_repo = [
        p["profile_id"]
        for p in profiles
        if p.get("source") == "recorded" and str(p.get("ref_dir", "")).startswith("voice_bank")
    ]
    if recorded_in_repo:
        print(f"[WARN]  Step 5b: recorded voice(s) found in repo voice_bank/: {recorded_in_repo} (move to models/tts/voices/!)")
    else:
        print(f"[OK]    Step 5b: {len(profiles)} voice bank profile(s) available")

    # 5c. Maya 2 isolated venv (/agent/maya2/.venv) + registration
    maya_py = Path(os.environ.get("MAYA2_PYTHON", "/agent/maya2/.venv/bin/python"))
    maya_ready = False
    if maya_py.is_file():
        chk = subprocess.run([str(maya_py), "-c", "import torch, maya3"], capture_output=True, text=True, check=False)
        maya_ready = chk.returncode == 0

    if not maya_ready:
        setup_sh = Path("scripts/setup_maya2_spike.sh")
        if setup_sh.is_file():
            print("[INFO]  Step 5c: Setting up Maya 2 isolated venv (note: maya-research/maya2-native weights are ~5 GB on first use)...")
            r_maya = subprocess.run(["bash", str(setup_sh)], check=False)
            maya_ready = r_maya.returncode == 0
            if not maya_ready:
                print("[FAIL]  Step 5c: scripts/setup_maya2_spike.sh failed")
                failed = True
        else:
            print("[WARN]  Step 5c: scripts/setup_maya2_spike.sh not found; skipping Maya 2 setup")

    if maya_ready:
        reg = _load_registry()
        maya_key = next(
            (k for k, v in reg.items() if "maya2" in k.lower() or "maya2" in str(v.get("repo_id", "")).lower()),
            None,
        )
        if maya_key:
            print(f"[OK]    Step 5c: Maya 2 already registered as {maya_key!r}")
        else:
            print("[INFO]  Step 5c: Registering maya-research/maya2-native (~5 GB download on first start)...")
            r_madd = subprocess.run(
                [sys.executable, "-m", "tools.load_tts", "add", "maya-research/maya2-native", "--backend", "pytorch", "-y"],
                check=False,
            )
            if r_madd.returncode == 0:
                print("[FIXED] Step 5c: registered Maya 2 as 'maya2-native'")
            else:
                print("[FAIL]  Step 5c: `tools.load_tts add maya-research/maya2-native` failed")
                failed = True

    # 6. Restart reminder (never start/stop/kill by port)
    if needs_local_tts_restart:
        print("[INFO]  Step 6: local-tts files/venv changed. If local-tts is already running, restart it by PID via your stack script before testing.")

    # 7. Verification
    local_tts_up = False
    try:
        with urllib.request.urlopen("http://127.0.0.1:8880/v1/models", timeout=2.0) as resp:
            if resp.status == 200:
                local_tts_up = True
    except Exception:
        pass

    if local_tts_up:
        print("[INFO]  Step 7: local-tts is running on :8880; running scripts/diagnose_qwen.py...")
        r_diag = subprocess.run([sys.executable, "scripts/diagnose_qwen.py"], check=False)
        if r_diag.returncode != 0:
            failed = True
    else:
        print("[OK]    Step 7: local-tts is not yet running on :8880. After starting the stack, run:")
        print("        python scripts/diagnose_qwen.py")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
