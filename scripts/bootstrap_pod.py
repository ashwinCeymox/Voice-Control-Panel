#!/usr/bin/env python3
"""Idempotent fresh-pod bootstrap driven by pod/engines.yaml.

Run on the pod using system Python:
    python3 scripts/bootstrap_pod.py
    python3 scripts/bootstrap_pod.py --skip-maya

Does NOT kill processes by port, restart the gateway, or touch LocalAI.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

# 1. Fix sys.path so `python3 scripts/bootstrap_pod.py` works without PYTHONPATH=.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

REGISTRY_PATH = REPO_ROOT / "models" / "tts" / "registry.json"
DEFAULT_MANIFEST_PATH = REPO_ROOT / "pod" / "engines.yaml"


def _ensure_yaml():
    """Import PyYAML, installing it into current Python if missing."""
    try:
        import yaml
        return yaml
    except ImportError:
        ok, out = _pip_install(Path(sys.executable), ["pyyaml"])
        if not ok:
            raise RuntimeError(f"PyYAML is required to read pod/engines.yaml and could not be installed: {out}")
        import yaml
        return yaml


def apply_pod_cache_env() -> Optional[Path]:
    """If POD_CACHE_DIR is set, point HF_HOME there and return the cache root."""
    raw = os.environ.get("POD_CACHE_DIR", "").strip()
    if not raw:
        return None
    cache_root = Path(raw)
    os.environ.setdefault("HF_HOME", str(cache_root / "huggingface"))
    return cache_root


def load_engines_manifest(path: Path = DEFAULT_MANIFEST_PATH) -> Dict[str, Any]:
    """Load and validate pod/engines.yaml."""
    if not path.is_file():
        raise FileNotFoundError(f"Manifest not found: {path}")
    yaml = _ensure_yaml()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("engines"), dict):
        raise ValueError(f"Invalid manifest format in {path}: expected top-level 'engines' mapping")
    return data


def parse_torch_version(torch_ver: str) -> Tuple[str, str]:
    """Split '2.10.0+cu128' into ('2.10.0', 'cu128'); returns (base, '') if no suffix."""
    raw = (torch_ver or "").strip()
    if "+" in raw:
        base, tag = raw.split("+", 1)
        return base.strip(), tag.strip()
    return raw, ""


def compute_torchaudio_install_spec(torch_ver: str, cuda_version: str = "") -> Tuple[str, List[str]]:
    """Return (base_version, pip_or_uv_args) to install matching torchaudio without touching torch."""
    base, tag = parse_torch_version(torch_ver)
    if not tag:
        cu = (cuda_version or "").strip()
        if cu and cu.lower() != "none":
            tag = f"cu{cu.replace('.', '')}"
        else:
            tag = "cpu"
    args = ["--no-deps", "--force-reinstall", f"torchaudio=={base}"]
    if tag:
        args.extend(["--index-url", f"https://download.pytorch.org/whl/{tag}"])
    return base, args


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


def ensure_venv_torch_match(venv_python: Path) -> Tuple[str, str]:
    """Check torch/torchaudio metadata in venv_python and align torchaudio if mismatched.

    Returns (status, detail) where status is 'ok', 'fixed', or 'fail'.
    """
    meta_code = (
        "import importlib.metadata as m\n"
        "def v(p):\n"
        "    try: return m.version(p)\n"
        "    except m.PackageNotFoundError: return ''\n"
        "t, ta = v('torch'), v('torchaudio')\n"
        "print(f\"{t}|{t.split('+',1)[0]}|{ta}|{ta.split('+',1)[0]}\")\n"
    )
    r_meta = subprocess.run([str(venv_python), "-c", meta_code], capture_output=True, text=True)
    if r_meta.returncode != 0:
        return "fail", f"metadata probe failed: {(r_meta.stderr or r_meta.stdout).strip()}"

    parts = (r_meta.stdout or "").strip().split("|")
    if len(parts) != 4 or not parts[1]:
        return "fail", "torch not found in venv metadata"
    t_ver, t_base, ta_ver, ta_base = parts
    if t_base == ta_base:
        return "ok", f"torch={t_ver}, torchaudio={ta_ver}"

    r_cu = subprocess.run(
        [str(venv_python), "-c", "import torch; print(torch.version.cuda or '')"],
        capture_output=True,
        text=True,
    )
    cuda_ver = (r_cu.stdout or "").strip() if r_cu.returncode == 0 else ""
    base, pip_args = compute_torchaudio_install_spec(t_ver, cuda_version=cuda_ver)
    ok, out = _pip_install(venv_python, pip_args)
    if not ok:
        return "fail", f"failed installing torchaudio=={base}: {out}"
    return "fixed", f"installed torchaudio=={base} (matched torch={t_ver})"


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


def _find_registry_key(reg: Dict[str, Dict[str, Any]], name: str, repo: str = "") -> Optional[str]:
    nl = name.strip().lower()
    rl = repo.strip().lower()
    for key, entry in reg.items():
        if key.strip().lower() == nl:
            return key
        erepo = str(entry.get("hf_repo") or entry.get("repo_id") or "").strip().lower()
        if rl and erepo == rl:
            return key
    return None


def _http_get_json(url: str, timeout: float = 2.5) -> Tuple[int, Optional[Dict[str, Any]]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, None
    except urllib.error.HTTPError as he:
        return he.code, None
    except Exception:
        return 0, None


def _http_post_bytes(url: str, payload: Dict[str, Any], timeout: float = 60.0) -> Tuple[int, bytes, float, str]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            return resp.status, data, (time.perf_counter() - t0) * 1000.0, ""
    except urllib.error.HTTPError as he:
        err = he.read().decode("utf-8", errors="replace")[:200]
        return he.code, b"", (time.perf_counter() - t0) * 1000.0, err
    except Exception as exc:
        return 0, b"", (time.perf_counter() - t0) * 1000.0, str(exc)


def _is_local_tts_pid(pid: int, proc_root: Path = Path("/proc")) -> bool:
    """Verify pid is alive and (when /proc is available) its cmdline is local-tts."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdline_path = proc_root / str(pid) / "cmdline"
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_bytes().decode("utf-8", errors="replace")
            return "local-tts" in raw
        except Exception:
            return False
    return True


def _find_local_tts_pid(
    port: int = 8880,
    repo_root: Path = REPO_ROOT,
    proc_root: Path = Path("/proc"),
) -> Optional[int]:
    pid_file = repo_root / ".run" / "local-tts.pid"
    if pid_file.is_file():
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            if _is_local_tts_pid(pid, proc_root=proc_root):
                return pid
        except ValueError:
            pass

    # Fallback: read-only listener lookup via lsof -> PID (never kill by port)
    if shutil.which("lsof"):
        res = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True)
        if res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if _is_local_tts_pid(pid, proc_root=proc_root):
                        return pid
    return None


def _read_proc_cmd_and_cwd(
    pid: int,
    proc_root: Path = Path("/proc"),
) -> Tuple[Optional[List[str]], Optional[Path]]:
    cmdline_path = proc_root / str(pid) / "cmdline"
    cwd_path = proc_root / str(pid) / "cwd"
    cmd: Optional[List[str]] = None
    cwd: Optional[Path] = None
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_bytes()
            parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
            if parts:
                cmd = parts
        except Exception:
            pass
    if cwd_path.exists():
        try:
            cwd = cwd_path.resolve()
        except Exception:
            pass
    return cmd, cwd


def _read_proc_environ(pid: int, proc_root: Path = Path("/proc")) -> Optional[Dict[str, str]]:
    """Read NUL-separated environment variables from /proc/<pid>/environ (never log/print it)."""
    env_path = proc_root / str(pid) / "environ"
    if not env_path.is_file():
        return None
    try:
        raw = env_path.read_bytes()
    except Exception:
        return None
    env: Dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry or b"=" not in entry:
            continue
        k, v = entry.split(b"=", 1)
        env[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env or None


def _wait_for_health(
    port: int,
    timeout_s: float = 180.0,
    log_path: Optional[Path] = None,
    path: str = "/health",
) -> bool:
    deadline = time.monotonic() + timeout_s
    last_print = 0.0
    while time.monotonic() < deadline:
        code, data = _http_get_json(f"http://127.0.0.1:{port}{path}", timeout=2.0)
        if code == 200 and (path != "/health" or not isinstance(data, dict) or data.get("ready", True)):
            return True
        now = time.monotonic()
        if log_path and log_path.is_file() and (now - last_print) >= 10.0:
            last_print = now
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = lines[-1] if lines else ""
            if tail:
                print(f"        ... waiting for :{port}{path} ({tail[:110]})")
        time.sleep(1.5)
    return False


def _restart_or_start_local_tts(
    local_tts_root: Path,
    port: int,
    restart_needed: bool,
    repo_root: Path = REPO_ROOT,
    proc_root: Path = Path("/proc"),
) -> bool:
    log_dir = repo_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "local-tts.log"
    run_dir = repo_root / ".run"
    run_dir.mkdir(parents=True, exist_ok=True)
    pid_file = run_dir / "local-tts.pid"

    pid = _find_local_tts_pid(port, repo_root=repo_root, proc_root=proc_root)
    if pid is None:
        models_code, _ = _http_get_json(f"http://127.0.0.1:{port}/v1/models", timeout=2.0)
        if models_code == 200:
            if not restart_needed:
                print(f"[OK]    local-tts already responding on :{port}/v1/models (PID not found; leaving untouched)")
                return True
            print(
                f"[FAIL]  local-tts is responding on :{port}/v1/models, but no local-tts PID was found; "
                "cannot safely restart without risking a duplicate instance."
            )
            return False

    if pid is not None and not restart_needed:
        print(f"[OK]    local-tts already running on :{port} (PID {pid})")
        return True

    cmd: Optional[List[str]] = None
    cwd: Path = local_tts_root
    proc_env: Optional[Dict[str, str]] = None
    if pid is not None and restart_needed:
        cmd, proc_cwd = _read_proc_cmd_and_cwd(pid, proc_root=proc_root)
        proc_env = _read_proc_environ(pid, proc_root=proc_root)
        if proc_cwd:
            cwd = proc_cwd
        print(f"[INFO]  Restarting local-tts PID {pid} so updated venv/code takes effect...")
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        exit_deadline = time.monotonic() + 12.0
        while time.monotonic() < exit_deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.3)
            except OSError:
                break
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            time.sleep(0.5)

    if not cmd:
        tts_bin = local_tts_root / ".venv" / "bin" / "local-tts"
        if not tts_bin.is_file():
            print(f"[FAIL]  local-tts binary missing at {tts_bin}")
            return False
        disabled = os.environ.get("TTS_DISABLED_ENGINES", "").split()
        cmd = [str(tts_bin), "server", "--host", "127.0.0.1", "--port", str(port), *disabled]

    with open(log_file, "ab") as lf:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=proc_env,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
    if _wait_for_health(port, timeout_s=180.0, log_path=log_file, path="/v1/models"):
        print(f"[FIXED] local-tts running on :{port} (PID {proc.pid}, cmd={' '.join(cmd[:4])})")
        return True
    print(f"[FAIL]  local-tts failed /v1/models on :{port} after launch (see {log_file})")
    return False


def _ensure_load_tts_registered_and_started(
    name: str,
    cfg: Dict[str, Any],
    download_wait_s: float = 300.0,
) -> Tuple[bool, Optional[int]]:
    reg = _load_registry()
    repo = str(cfg.get("repo") or "")
    reg_key = _find_registry_key(reg, name, repo)
    if reg_key:
        print(f"[OK]    {name}: already registered as {reg_key!r}")
    else:
        notice = cfg.get("download_notice", "")
        notice_str = f" ({notice} on first start)" if notice else ""
        print(f"[INFO]  {name}: registering {repo}{notice_str}...")
        r_add = subprocess.run(
            [sys.executable, "-m", "tools.load_tts", "add", repo, "--backend", str(cfg.get("backend", "pytorch")), "-y"],
            cwd=str(REPO_ROOT),
            check=False,
        )
        if r_add.returncode != 0:
            print(f"[FAIL]  {name}: `tools.load_tts add {repo}` failed")
            return False, None
        reg = _load_registry()
        reg_key = _find_registry_key(reg, name, repo) or name

    if cfg.get("engine_source") and reg_key in reg:
        desired_src = str(cfg["engine_source"])
        if reg[reg_key].get("engine_source") != desired_src:
            reg[reg_key]["engine_source"] = desired_src
            _save_registry(reg)
            print(f"[FIXED] {name}: set engine_source={desired_src!r}")

    entry = reg.get(reg_key, {})
    port = entry.get("port")
    pid = entry.get("pid")
    alive = False
    if entry.get("status") == "running" and pid:
        try:
            os.kill(int(pid), 0)
            alive = True
        except OSError:
            alive = False

    if alive and port:
        code, data = _http_get_json(f"http://127.0.0.1:{port}/health", timeout=2.0)
        if code == 200 and (not isinstance(data, dict) or data.get("ready", True)):
            print(f"[OK]    {name}: already running on :{port} (PID {pid})")
            return True, int(port)

    print(f"[INFO]  {name}: starting via tools.load_tts start {reg_key}...")
    r_start = subprocess.run(
        [sys.executable, "-m", "tools.load_tts", "start", reg_key, "--wait-timeout", str(int(download_wait_s))],
        cwd=str(REPO_ROOT),
        check=False,
    )
    reg = _load_registry()
    port = reg.get(reg_key, {}).get("port")
    log_path = REPO_ROOT / "models" / "tts" / f"{reg_key}.log"
    if r_start.returncode == 0 and port and _wait_for_health(int(port), timeout_s=download_wait_s, log_path=log_path):
        print(f"[FIXED] {name}: healthy on :{port}")
        return True, int(port)

    print(f"[FAIL]  {name}: start/health failed.")
    if log_path.is_file():
        tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        print(f"--- Last {len(tail)} lines of {log_path} ---")
        for ln in tail:
            print(f"  {ln}")
    return False, int(port) if port else None


def _print_report_table(rows: List[Dict[str, str]]) -> None:
    print("\n=== Pod TTS Stack Report ===")
    headers = ("ENGINE", "PORT", "HEALTH", "SYNTHESIS", "STATUS")
    widths = [max(len(h), *(len(r[h.lower()]) for r in rows)) for h in headers]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for r in rows:
        print(fmt.format(*(r[h.lower()] for h in headers)))
    print("\n[INFO] To reload gateway routing/models, restart gateway by PID (do NOT kill by port):")
    print('  kill "$(cat .run/gateway.pid)"')
    print("  sleep 3")
    print("  set -a; source .env; set +a")
    print("  nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips='*' >> logs/backend.log 2>&1 & echo $! > .run/gateway.pid")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotent fresh-pod bootstrap for TTS engines and profiles")
    parser.add_argument("--skip-maya", action="store_true", help="Skip Maya 2 setup, registration, and start")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH, help="Path to pod/engines.yaml")
    parser.add_argument("--dry-run", action="store_true", help="Print planned actions and sample report without changing the host")
    args = parser.parse_args(argv)

    cache_root = apply_pod_cache_env()
    manifest = load_engines_manifest(args.manifest)
    engines_cfg: Dict[str, Any] = manifest["engines"]

    if args.dry_run:
        rows = []
        for eng_name, cfg in engines_cfg.items():
            if args.skip_maya and "maya" in eng_name.lower():
                continue
            rows.append({
                "engine": eng_name,
                "port": str(cfg.get("port") or "8890+"),
                "health": "dry-run",
                "synthesis": "skipped",
                "status": "DRY_RUN",
            })
        _print_report_table(rows)
        return 0

    failed = False
    report_rows: List[Dict[str, str]] = []

    # 1. Ensure huggingface_hub in current Python
    try:
        import huggingface_hub  # noqa: F401
        print("[OK]    huggingface_hub available in current Python")
    except ImportError:
        ok, out = _pip_install(Path(sys.executable), ["huggingface_hub>=0.20.0"])
        if ok:
            print("[FIXED] Installed huggingface_hub>=0.20.0 in current Python")
        else:
            print(f"[FAIL]  huggingface_hub install failed: {out}")
            failed = True

    # 2. Qwen / local-tts
    qwen_cfg = engines_cfg.get("qwen", {})
    if qwen_cfg:
        local_tts_root = Path(os.environ.get("LOCAL_TTS_ROOT", str(qwen_cfg.get("venv_dir") or "/agent/local-tts")))
        venv_python = local_tts_root / ".venv" / "bin" / "python"
        models_py = local_tts_root / "src" / "local_tts" / "server" / "models.py"
        qwen_port = int(qwen_cfg.get("port", 8880))
        needs_restart = False
        qwen_ok = True

        if not venv_python.is_file():
            print(f"[FAIL]  qwen: local-tts venv Python missing at {venv_python}")
            qwen_ok = False
        else:
            st, msg = ensure_venv_torch_match(venv_python)
            if st == "ok":
                print(f"[OK]    qwen: {msg}")
            elif st == "fixed":
                print(f"[FIXED] qwen: {msg}")
                needs_restart = True
            else:
                print(f"[FAIL]  qwen: {msg}")
                qwen_ok = False

            for pkg in qwen_cfg.get("packages", ["qwen_tts"]):
                r_pkg = subprocess.run([str(venv_python), "-c", f"import {pkg}"], capture_output=True, text=True)
                if r_pkg.returncode == 0:
                    print(f"[OK]    qwen: {pkg} importable")
                else:
                    ok, out = _pip_install(venv_python, [pkg])
                    if ok:
                        print(f"[FIXED] qwen: installed {pkg}")
                        needs_restart = True
                    else:
                        print(f"[FAIL]  qwen: failed to install {pkg}: {out}")
                        qwen_ok = False

            r_ver = subprocess.run(
                [str(venv_python), "-c", "import torch, torchaudio, qwen_tts"],
                capture_output=True,
                text=True,
            )
            if r_ver.returncode != 0:
                print(f"[FAIL]  qwen: `import torch, torchaudio, qwen_tts` failed: {(r_ver.stderr or '').strip()}")
                qwen_ok = False

        if qwen_cfg.get("patch_models_py", True) and models_py.is_file():
            src = models_py.read_text(encoding="utf-8", errors="replace")
            if re.search(r"model_id\s*:\s*str\s*=\s*[\"']kokoro[\"']", src):
                backup = models_py.with_suffix(".py.bak")
                if not backup.exists():
                    shutil.copy2(models_py, backup)
                models_py.write_text(
                    re.sub(r'(model_id\s*:\s*str)\s*=\s*["\']kokoro["\']', r"\1", src),
                    encoding="utf-8",
                )
                print(f"[FIXED] qwen: patched {models_py} (removed kokoro default)")
                needs_restart = True

        if qwen_ok:
            qwen_ok = _restart_or_start_local_tts(local_tts_root, qwen_port, needs_restart)

        if qwen_ok:
            r_diag = subprocess.run([sys.executable, str(REPO_ROOT / "scripts" / "diagnose_qwen.py")], cwd=str(REPO_ROOT), capture_output=True, text=True)
            if r_diag.returncode != 0:
                print("[FAIL]  diagnose_qwen.py failed:")
                print(r_diag.stdout)
                print(r_diag.stderr)
                qwen_ok = False
            else:
                print("[OK]    diagnose_qwen.py passed")

        h_code, _ = _http_get_json(f"http://127.0.0.1:{qwen_port}/v1/models")
        synth_cfg = qwen_cfg.get("test_synthesis", {})
        s_code, s_bytes, s_ms, s_err = _http_post_bytes(
            f"http://127.0.0.1:{qwen_port}/v1/text-to-speech/{synth_cfg.get('voice', 'ryan')}/stream",
            {"text": synth_cfg.get("text", "Hello."), "model_id": synth_cfg.get("model_id", "qwen")},
        )
        synth_ok = s_code == 200 and len(s_bytes) > 0
        if not synth_ok:
            qwen_ok = False
        if not qwen_ok:
            failed = True
        report_rows.append({
            "engine": "qwen (local-tts)",
            "port": str(qwen_port),
            "health": f"HTTP {h_code}" if h_code else "DOWN",
            "synthesis": f"{len(s_bytes)} B / {s_ms:.0f} ms" if synth_ok else f"ERR ({s_code}: {s_err[:40]})",
            "status": "OK" if qwen_ok else "FAILED",
        })

    # 3. OmniVoice & Maya 2 (load-tts engines)
    for eng_name, cfg in engines_cfg.items():
        if cfg.get("type") != "load-tts":
            continue
        is_maya = "maya" in eng_name.lower()
        if is_maya and args.skip_maya:
            print(f"[SKIP]  {eng_name}: skipped via --skip-maya")
            continue

        eng_ok = True
        if is_maya:
            default_maya_venv = (
                str(cache_root / "maya2" / ".venv")
                if cache_root
                else str(cfg.get("venv") or "/agent/maya2/.venv")
            )
            maya_py = Path(os.environ.get("MAYA2_PYTHON") or f"{default_maya_venv}/bin/python")
            if not maya_py.is_file():
                setup_sh = REPO_ROOT / str(cfg.get("setup_script") or "scripts/setup_maya2_spike.sh")
                print(f"[INFO]  {eng_name}: setting up isolated venv via {setup_sh} ({cfg.get('download_notice', '~4.7 GB')} on first start)...")
                if subprocess.run(["bash", str(setup_sh)], cwd=str(REPO_ROOT), check=False).returncode != 0:
                    eng_ok = False

            req_imports = cfg.get("required_imports") or ["torch", "fastapi", "uvicorn", "numpy", "maya3"]
            if eng_ok and maya_py.is_file():
                imp_stmt = f"import {', '.join(req_imports)}"
                chk = subprocess.run([str(maya_py), "-c", imp_stmt], capture_output=True, text=True)
                if chk.returncode != 0:
                    extras = list(cfg.get("extra_packages") or ["fastapi", "uvicorn", "numpy"])
                    print(f"[INFO]  {eng_name}: installing missing packages ({', '.join(extras)}) into {maya_py}...")
                    ok, out = _pip_install(maya_py, extras, use_uv_fallback=False)
                    if not ok:
                        print(f"[FAIL]  {eng_name}: package install failed: {out}")
                        eng_ok = False
                    else:
                        chk2 = subprocess.run([str(maya_py), "-c", imp_stmt], capture_output=True, text=True)
                        if chk2.returncode != 0:
                            print(f"[FAIL]  {eng_name}: `{imp_stmt}` still failed: {(chk2.stderr or '').strip()}")
                            eng_ok = False
                if eng_ok:
                    print(f"[OK]    {eng_name}: verified `{imp_stmt}` in {maya_py}")

        port: Optional[int] = None
        if eng_ok:
            eng_ok, port = _ensure_load_tts_registered_and_started(
                eng_name, cfg, download_wait_s=420.0 if is_maya else 180.0
            )

        h_code = 0
        s_code, s_bytes, s_ms, s_err = 0, b"", 0.0, "not started"
        if port:
            h_code, _ = _http_get_json(f"http://127.0.0.1:{port}/health")
            if eng_ok:
                synth_cfg = cfg.get("test_synthesis", {})
                s_code, s_bytes, s_ms, s_err = _http_post_bytes(
                    f"http://127.0.0.1:{port}/v1/audio/speech",
                    {
                        "input": synth_cfg.get("text", "Hello."),
                        "voice": synth_cfg.get("voice", "auto"),
                        "language": synth_cfg.get("language", "en"),
                        "response_format": "pcm",
                    },
                )
        synth_ok = eng_ok and s_code == 200 and len(s_bytes) > 0
        if not synth_ok:
            eng_ok = False
            failed = True
        report_rows.append({
            "engine": eng_name,
            "port": str(port or "-"),
            "health": f"HTTP {h_code}" if h_code else "DOWN",
            "synthesis": f"{len(s_bytes)} B / {s_ms:.0f} ms" if synth_ok else f"ERR ({s_code}: {s_err[:40]})",
            "status": "OK" if eng_ok else "FAILED",
        })

    # 4. Voice bank profiles (designed synthetic profiles from voice_bank/)
    from tools.load_tts.voice_bank import list_bank_profiles

    profiles = list_bank_profiles()
    print(f"[OK]    voice_bank: {len(profiles)} profile(s) available")

    _print_report_table(report_rows)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
