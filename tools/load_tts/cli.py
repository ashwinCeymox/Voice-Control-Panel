"""CLI entry point for `load-tts` (python -m tools.load_tts <command>)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, Optional
import urllib.error
import urllib.request

from tools.load_tts.inspector import (
    OMNIVOICE_ENGINE_SOURCES,
    PYTORCH_MODELS,
    SIGNATURES,
    detect_backend,
    download_model,
    inspect_repo,
    parse_repo_id,
    resolve_omnivoice_engine,
    resolve_pytorch_model,
)
from tools.load_tts.voice_bank import (
    AUDITION_DIR_NAME,
    VOICES_ROOT,
    get_profile_dir,
    list_bank_profiles,
    resample_wav_to_24k_mono,
    validate_profile_id,
)

MODELS_ROOT = Path("models/tts")
REGISTRY_PATH = MODELS_ROOT / "registry.json"
PORT_RANGE = range(8890, 8900)


def _load_registry() -> Dict[str, Dict[str, Any]]:
    if not REGISTRY_PATH.is_file():
        return {}
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_registry(registry: Dict[str, Dict[str, Any]]) -> None:
    MODELS_ROOT.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")


def _lookup_registry_entry(
    registry: Dict[str, Dict[str, Any]],
    name: str,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Look up a model in registry.json case-insensitively."""
    if name in registry:
        return name, registry[name]
    lower = name.strip().lower()
    for key, val in registry.items():
        if key.strip().lower() == lower:
            return key, val
    return None, None


def _ensure_torch_in_interpreter(
    python_executable: Optional[str] = None,
    setup_script: Optional[str] = None,
) -> bool:
    """Return True if the target Python interpreter exists and can import torch."""
    if not python_executable or python_executable == sys.executable:
        try:
            import importlib

            importlib.import_module("torch")
            return True
        except ImportError:
            print(
                "ERROR: This Python has no torch. Run load-tts with system Python "
                "(/usr/bin/python3) or deactivate the venv."
            )
            return False

    py_path = Path(python_executable)
    if not py_path.is_file():
        hint = f" Run: bash {setup_script}" if setup_script else ""
        print(f"ERROR: Python interpreter not found at {python_executable}.{hint}")
        return False

    try:
        res = subprocess.run(
            [str(py_path), "-c", "import torch"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:
        print(f"ERROR: Failed checking torch in {python_executable}: {exc}")
        return False

    if res.returncode != 0:
        hint = f" Run: bash {setup_script}" if setup_script else ""
        detail = (res.stderr or res.stdout or "").strip().splitlines()[-1:] or [""]
        print(f"ERROR: 'import torch' failed in {python_executable} ({detail[0]}).{hint}")
        return False
    return True


def _is_pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _format_size(size_mb: float) -> str:
    if size_mb >= 1024:
        return f"{size_mb / 1024:.1f} GB"
    return f"{int(round(size_mb))} MB"


def cmd_add(args: argparse.Namespace) -> int:
    info = inspect_repo(args.url)
    repo_id = info["repo_id"]
    model_name = repo_id.split("/", 1)[1]
    backend = args.backend if getattr(args, "backend", "auto") != "auto" else info.get("backend", "onnx")
    pt_match = resolve_pytorch_model(repo_id)
    model_type = args.type or info["model_type"] or (pt_match[1]["backend"] if pt_match else None)

    print(f"Repository : {repo_id}")
    print(f"Backend    : {backend}")
    print(f"Type       : {model_type or 'unknown'}")
    print(f"Size       : {_format_size(info['total_size_mb'])} ({info['total_size_mb']} MB)")
    print(f"Languages  : {', '.join(info['languages']) or 'unspecified'}")
    print(f"License    : {info['license']}")
    print(f"ONNX files : {len(info['onnx_files'])}")

    if backend == "pytorch":
        pt_cfg = pt_match[1] if pt_match else {}
        py_exec = pt_cfg.get("python_executable")
        setup_script = pt_cfg.get("setup_script")
        if not _ensure_torch_in_interpreter(py_exec, setup_script):
            return 1
        if not info["is_pytorch"] and not pt_match:
            print("ERROR: No PyTorch weights (.safetensors/.bin/.pt) found in repository.")
            return 1
        target_dir = MODELS_ROOT / model_name
        languages = (
            [x.strip() for x in args.languages.split(",") if x.strip()]
            if args.languages
            else (info["languages"] or pt_cfg.get("languages") or [])
        )
        registry = _load_registry()
        entry_data: Dict[str, Any] = {
            "repo_id": repo_id,
            "hf_repo": repo_id,
            "backend": "pytorch",
            "model_type": model_type or "pytorch",
            "pip_package": pt_cfg.get("pip_package", ""),
            "sample_rate": pt_cfg.get("sample_rate", 24000),
            "model_dir": str(target_dir),
            "languages": languages,
            "license": info["license"],
            "size_mb": info["total_size_mb"],
            "port": None,
            "pid": None,
            "status": "stopped",
            "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if py_exec:
            entry_data["python_executable"] = py_exec
        if pt_cfg.get("server_module"):
            entry_data["server_module"] = pt_cfg["server_module"]
        if setup_script:
            entry_data["setup_script"] = setup_script
        registry[model_name] = entry_data
        _save_registry(registry)
        print(f"Registered PyTorch model. Run: python -m tools.load_tts start {model_name}")
        return 0

    if not info["is_onnx"]:
        print("ERROR: No ONNX files found. Use --backend pytorch for PyTorch models.")
        return 1

    if not model_type:
        choices = "/".join([*SIGNATURES.keys(), "skip"])
        answer = input(f"Could not auto-detect model type. What is it? [{choices}]: ").strip().lower()
        if not answer or answer == "skip":
            print("Cancelled.")
            return 1
        model_type = answer

    if not args.yes:
        if info["total_size_mb"] > 1024:
            prompt = f"Download {_format_size(info['total_size_mb'])} (>1GB)? [y/n]: "
        else:
            prompt = f"Download {info['total_size_mb']} MB? [y/n]: "
        confirm = input(prompt).strip().lower()
        if confirm not in ("y", "yes"):
            print("Cancelled.")
            return 0

    target_dir = MODELS_ROOT / model_name
    print(f"Downloading to {target_dir}...")
    download_model(repo_id, target_dir, onnx_only=True)

    languages = (
        [x.strip() for x in args.languages.split(",") if x.strip()]
        if args.languages
        else info["languages"]
    )

    registry = _load_registry()
    registry[model_name] = {
        "repo_id": repo_id,
        "model_type": model_type,
        "model_dir": str(target_dir),
        "languages": languages,
        "license": info["license"],
        "size_mb": info["total_size_mb"],
        "port": None,
        "pid": None,
        "status": "stopped",
        "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _save_registry(registry)
    print(f"Installed. Run: python -m tools.load_tts start {model_name}")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    registry = _load_registry()
    if not registry:
        print("No models installed.")
        return 0

    print(f"{'NAME':<32} {'TYPE':<11} {'PORT':<6} {'STATUS':<10} {'SIZE'}")
    for name, entry in registry.items():
        status = entry.get("status", "stopped")
        pid = entry.get("pid")
        if status == "running" and not _is_pid_alive(pid):
            status = "stopped"
        port_str = str(entry["port"]) if (status == "running" and entry.get("port")) else "-"
        size_str = _format_size(float(entry.get("size_mb", 0)))
        print(f"{name:<32} {entry.get('model_type', '-'):<11} {port_str:<6} {status:<10} {size_str}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    registry = _load_registry()
    target_name, entry = _lookup_registry_entry(registry, args.name)
    if target_name is None:
        target_name = args.name
    requested_backend = getattr(args, "backend", "auto")

    if not entry:
        pt_match = resolve_pytorch_model(target_name)
        if pt_match is not None:
            pt_name, pt_cfg = pt_match
            matched_key, matched_entry = _lookup_registry_entry(registry, pt_name)
            if matched_key and matched_entry:
                target_name = matched_key
                entry = matched_entry
            else:
                target_name = pt_name
                entry = {
                    "repo_id": pt_cfg["hf_repo"],
                    "hf_repo": pt_cfg["hf_repo"],
                    "backend": "pytorch",
                    "model_type": pt_cfg["backend"],
                    "pip_package": pt_cfg["pip_package"],
                    "sample_rate": pt_cfg["sample_rate"],
                    "model_dir": str(MODELS_ROOT / pt_name),
                    "languages": ["multilingual"],
                    "license": "unknown",
                    "size_mb": 0,
                    "port": None,
                    "pid": None,
                    "status": "stopped",
                    "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
                registry[target_name] = entry
                _save_registry(registry)
        elif requested_backend == "pytorch":
            repo_id = parse_repo_id(target_name) if "/" in target_name else target_name
            short = repo_id.split("/", 1)[-1]
            target_name = short
            entry = {
                "repo_id": repo_id,
                "hf_repo": repo_id,
                "backend": "pytorch",
                "model_type": cfg["backend"],
                "pip_package": cfg.get("pip_package", ""),
                "sample_rate": cfg.get("sample_rate", 24000),
                "model_dir": str(MODELS_ROOT / short),
                "languages": cfg.get("languages", []),
                "license": "unknown",
                "size_mb": 0,
                "port": None,
                "pid": None,
                "status": "stopped",
                "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if cfg.get("python_executable"):
                entry["python_executable"] = cfg["python_executable"]
            if cfg.get("server_module"):
                entry["server_module"] = cfg["server_module"]
            if cfg.get("setup_script"):
                entry["setup_script"] = cfg["setup_script"]
            registry[target_name] = entry
            _save_registry(registry)
        else:
            print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
            return 1

    if entry.get("status") == "running" and _is_pid_alive(entry.get("pid")):
        print(f"Already running on :{entry.get('port')}")
        return 0

    used_ports = {
        int(e["port"])
        for e in registry.values()
        if e.get("status") == "running" and _is_pid_alive(e.get("pid")) and e.get("port")
    }
    if args.port is not None:
        port = int(args.port)
    else:
        port = next((p for p in PORT_RANGE if p not in used_ports), None)
        if port is None:
            print("ERROR: No free ports in range 8890-8899.")
            return 1

    backend = (
        requested_backend
        if requested_backend != "auto"
        else entry.get("backend") or detect_backend(model_name_or_repo=target_name)
    )

    log_path = MODELS_ROOT / f"{target_name}.log"
    MODELS_ROOT.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "ab")
    if backend == "pytorch":
        pt_match = resolve_pytorch_model(entry.get("repo_id") or target_name)
        pt_cfg = pt_match[1] if pt_match else {}
        py_exec = entry.get("python_executable") or pt_cfg.get("python_executable") or sys.executable
        setup_script = entry.get("setup_script") or pt_cfg.get("setup_script")
        if not _ensure_torch_in_interpreter(py_exec, setup_script):
            return 1
        requested_engine = getattr(args, "engine", None)
        engine_source = (
            requested_engine
            or os.environ.get("OMNIVOICE_ENGINE")
            or entry.get("engine_source")
            or "pypi"
        ).strip().lower()
        model_type_str = (entry.get("model_type") or "omnivoice").lower()
        if model_type_str == "omnivoice":
            engine_source, _ = resolve_omnivoice_engine(engine_source)
            entry["engine_source"] = engine_source
        server_module = (
            entry.get("server_module")
            or pt_cfg.get("server_module")
            or (
                "tools.load_tts.backends.maya2_server"
                if model_type_str == "maya2"
                else "tools.load_tts.backends.pytorch_server"
            )
        )
        cmd = [
            py_exec,
            "-m",
            server_module,
            "--model-name",
            target_name,
            "--hf-repo",
            entry.get("hf_repo") or entry["repo_id"],
            "--backend",
            model_type_str,
            "--pip-package",
            entry.get("pip_package") or "",
            "--engine-source",
            engine_source,
            "--sample-rate",
            str(entry.get("sample_rate") or 24000),
            "--port",
            str(port),
        ]
        wait_s = float(
            getattr(args, "wait_timeout", None)
            or os.environ.get("LOAD_TTS_START_TIMEOUT")
            or entry.get("start_timeout_s")
            or (420.0 if model_type_str in ("maya2", "parler") else 180.0)
        )
    else:
        cmd = [
            sys.executable,
            "-m",
            "tools.load_tts.server",
            "--model-dir",
            entry["model_dir"],
            "--model-type",
            entry["model_type"],
            "--port",
            str(port),
        ]
        wait_s = 30.0
    proc = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_file.close()

    health_url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + wait_s
    healthy = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"ERROR: Server exited early (code={proc.returncode}). Check {log_path}")
            return 1
        try:
            with urllib.request.urlopen(health_url, timeout=1.0) as resp:
                if resp.status == 200:
                    healthy = True
                    break
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)

    if not healthy:
        proc.terminate()
        print(f"ERROR: Server failed health check within {int(wait_s)}s. Check {log_path}")
        return 1

    entry["port"] = port
    entry["pid"] = proc.pid
    entry["status"] = "running"
    _save_registry(registry)
    print(f"Started {target_name} on :{port} (backend={backend})")
    print(f"Endpoint: http://localhost:{port}/v1/text-to-speech/{{voice_id}}/stream")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    registry = _load_registry()
    reg_key, entry = _lookup_registry_entry(registry, args.name)
    if not entry or not reg_key:
        print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
        return 1

    pid = entry.get("pid")
    old_port = entry.get("port")
    if entry.get("status") != "running" or not _is_pid_alive(pid):
        entry["status"] = "stopped"
        entry["pid"] = None
        _save_registry(registry)
        print("Not running")
        return 0

    sig = signal.SIGKILL if args.force else signal.SIGTERM
    try:
        os.kill(int(pid), sig)
    except OSError:
        pass

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.25)

    if _is_pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except OSError:
            pass

    entry["status"] = "stopped"
    entry["pid"] = None
    _save_registry(registry)
    print(f"Stopped {reg_key} (was on :{old_port})")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    registry = _load_registry()
    reg_key, entry = _lookup_registry_entry(registry, args.name)
    if not entry or not reg_key:
        print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
        return 1

    if entry.get("status") == "running" and _is_pid_alive(entry.get("pid")):
        stop_args = argparse.Namespace(name=reg_key, force=False)
        cmd_stop(stop_args)
        registry = _load_registry()
        _, entry = _lookup_registry_entry(registry, reg_key)
        entry = entry or {}

    model_dir = Path(entry.get("model_dir", MODELS_ROOT / reg_key))
    if model_dir.exists():
        shutil.rmtree(model_dir)
    log_path = MODELS_ROOT / f"{reg_key}.log"
    if log_path.exists():
        log_path.unlink()

    registry.pop(reg_key, None)
    _save_registry(registry)
    print(f"Removed {reg_key}")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    registry = _load_registry()
    reg_key, entry = _lookup_registry_entry(registry, args.name)
    if not entry or not reg_key:
        print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
        return 1

    status = entry.get("status", "stopped")
    pid = entry.get("pid")
    if status == "running" and not _is_pid_alive(pid):
        status = "stopped"

    print(f"Name      : {reg_key}")
    print(f"Type      : {entry.get('model_type')}")
    print(f"HF Repo   : https://huggingface.co/{entry.get('repo_id')}")
    print(f"Path      : {entry.get('model_dir')}")
    print(f"Size      : {_format_size(float(entry.get('size_mb', 0)))}")
    print(f"Languages : {', '.join(entry.get('languages') or []) or 'unspecified'}")
    print(f"License   : {entry.get('license', 'unknown')}")
    print(f"Status    : {status}")
    if status == "running":
        port = entry.get("port")
        print(f"Port      : {port}")
        print(f"PID       : {pid}")
        print(f"Endpoint  : http://localhost:{port}/v1/audio/speech")
    return 0


def _find_running_omnivoice_port() -> Optional[int]:
    registry = _load_registry()
    for name, entry in registry.items():
        mtype = str(entry.get("model_type") or "").lower()
        repo = str(entry.get("hf_repo") or entry.get("repo_id") or "").lower()
        if mtype == "omnivoice" or "omnivoice" in name.lower() or "omnivoice" in repo:
            if entry.get("status") == "running" and _is_pid_alive(entry.get("pid")) and entry.get("port"):
                return int(entry["port"])
    return None


def _warn_duration_if_needed(duration_s: float) -> None:
    if duration_s < 3.0 or duration_s > 15.0:
        print(
            f"WARNING: Reference audio duration is {duration_s:.2f}s "
            "(recommended 5-10s; outside 3-15s bounds)."
        )


def cmd_voice_audition(args: argparse.Namespace) -> int:
    try:
        pid = validate_profile_id(args.profile_id)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1

    port = _find_running_omnivoice_port()
    if port is None:
        print(
            "ERROR: OmniVoice server is not running.\n"
            "Start it first with:\n"
            "  python -m tools.load_tts start OmniVoice"
        )
        return 1

    aud_dir = VOICES_ROOT / AUDITION_DIR_NAME / pid
    aud_dir.mkdir(parents=True, exist_ok=True)
    voice_arg = f"custom:{args.instruct}"
    url = f"http://127.0.0.1:{port}/v1/audio/speech"

    for idx in range(1, int(args.candidates) + 1):
        body = json.dumps(
            {
                "input": args.text,
                "voice": voice_arg,
                "language": args.language,
                "response_format": "wav",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=180.0) as resp:
            wav_bytes = resp.read()
        out_path = aud_dir / f"cand_{idx}.wav"
        out_path.write_bytes(wav_bytes)
        print(f"Saved candidate {idx}/{args.candidates}: {out_path}")

    meta = {
        "profile_id": pid,
        "instruct": args.instruct,
        "text": args.text,
        "language": args.language or "",
        "candidates": int(args.candidates),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (aud_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"\nListen to candidates in {aud_dir}, then save one with:")
    print(f"  python -m tools.load_tts voice save {pid} --pick 1 --language <lang> --gender <gender>")
    return 0


def cmd_voice_save(args: argparse.Namespace) -> int:
    try:
        pid = validate_profile_id(args.profile_id)
        prof_dir = get_profile_dir(pid)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1

    aud_dir = VOICES_ROOT / AUDITION_DIR_NAME / pid
    cand_wav = aud_dir / f"cand_{int(args.pick)}.wav"
    if not cand_wav.is_file():
        print(f"ERROR: Candidate file not found: {cand_wav}")
        return 1

    aud_meta: Dict[str, Any] = {}
    if (aud_dir / "meta.json").is_file():
        aud_meta = json.loads((aud_dir / "meta.json").read_text(encoding="utf-8"))

    ref_text = (args.text or aud_meta.get("text") or "").strip()
    if not ref_text:
        print("ERROR: Reference transcript missing; pass --text '...'")
        return 1

    prof_dir.mkdir(parents=True, exist_ok=True)
    duration_s = resample_wav_to_24k_mono(cand_wav, prof_dir / "ref.wav")
    _warn_duration_if_needed(duration_s)
    (prof_dir / "ref.txt").write_text(ref_text + "\n", encoding="utf-8")
    meta = {
        "name": args.name or pid.replace("_", " ").replace("-", " ").title(),
        "language": args.language,
        "gender": args.gender,
        "source": "designed",
        "instruct": aud_meta.get("instruct", ""),
        "duration_s": round(duration_s, 2),
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (prof_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"Saved voice profile 'profile:{pid}' ({duration_s:.2f}s, 24kHz mono) to {prof_dir}")
    print("Note: A profile for a given language (e.g. Malayalam) should use a reference in that same language; cloning works across languages, but the reference's accent carries over.")
    return 0


def cmd_voice_import(args: argparse.Namespace) -> int:
    try:
        pid = validate_profile_id(args.profile_id)
        prof_dir = get_profile_dir(pid)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1

    src_wav = Path(args.wav)
    if not src_wav.is_file():
        print(f"ERROR: Source WAV not found: {src_wav}")
        return 1
    ref_text = (args.text or "").strip()
    if not ref_text:
        print("ERROR: --text (exact transcript of the reference WAV) is required.")
        return 1

    prof_dir.mkdir(parents=True, exist_ok=True)
    duration_s = resample_wav_to_24k_mono(src_wav, prof_dir / "ref.wav")
    _warn_duration_if_needed(duration_s)
    (prof_dir / "ref.txt").write_text(ref_text + "\n", encoding="utf-8")
    meta = {
        "name": args.name or pid.replace("_", " ").replace("-", " ").title(),
        "language": args.language,
        "gender": args.gender,
        "source": "recorded",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (prof_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"Imported voice profile 'profile:{pid}' ({duration_s:.2f}s, 24kHz mono) to {prof_dir}")
    print("Note: A profile for a given language (e.g. Malayalam) should use a reference in that same language; cloning works across languages, but the reference's accent carries over.")
    return 0


def cmd_voice_list(_args: argparse.Namespace) -> int:
    profiles = list_bank_profiles()
    if not profiles:
        print("No voice profiles saved in models/tts/voices/.")
        return 0
    print(f"{'VOICE ID':<28} {'NAME':<22} {'LANG':<10} {'GENDER':<8} {'SOURCE'}")
    for p in profiles:
        print(f"{p['voice_id']:<28} {p['name']:<22} {p['language']:<10} {p['gender']:<8} {p['source']}")
    return 0


def cmd_voice_remove(args: argparse.Namespace) -> int:
    try:
        pid = validate_profile_id(args.profile_id)
        prof_dir = get_profile_dir(pid)
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    if not prof_dir.exists():
        print(f"ERROR: Voice profile {pid!r} not found.")
        return 1
    shutil.rmtree(prof_dir)
    print(f"Removed voice profile 'profile:{pid}'")
    return 0


def build_parser() -> argparse.ArgumentParser:
    epilog = (
        "Usage:\n"
        "  python -m tools.load_tts start <model>                          # auto-detect backend\n"
        "  python -m tools.load_tts start omnivoice                        # PyTorch model\n"
        "  python -m tools.load_tts start vits-piper-en_US-lessac-medium   # ONNX model\n"
        "  python -m tools.load_tts stop <model>\n"
        "  python -m tools.load_tts list"
    )
    parser = argparse.ArgumentParser(
        prog="python -m tools.load_tts",
        description="Temporary ONNX & PyTorch TTS model loader",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="Inspect and register/download a TTS model from HuggingFace")
    p_add.add_argument("url", help="HuggingFace URL or repo ID")
    p_add.add_argument("--type", help="Override detected model type")
    p_add.add_argument("--backend", choices=["auto", "onnx", "pytorch"], default="auto", help="Backend type")
    p_add.add_argument("--languages", help="Comma-separated language codes")
    p_add.add_argument("-y", "--yes", action="store_true", help="Skip download confirmation prompt")
    p_add.set_defaults(func=cmd_add)

    p_list = sub.add_parser("list", help="List installed load-tts models")
    p_list.set_defaults(func=cmd_list)

    p_start = sub.add_parser("start", help="Start a temporary TTS server (ONNX or PyTorch)")
    p_start.add_argument("name", help="Model name in registry or HuggingFace repo (e.g. omnivoice, k2-fsa/OmniVoice)")
    p_start.add_argument("--port", type=int, help="Port to bind (default: auto 8890-8899)")
    p_start.add_argument("--backend", choices=["auto", "onnx", "pytorch"], default="auto", help="Backend override")
    p_start.add_argument(
        "--engine",
        choices=list(OMNIVOICE_ENGINE_SOURCES.keys()),
        default=None,
        help="OmniVoice package source (pypi or fork; overrides OMNIVOICE_ENGINE)",
    )
    p_start.add_argument(
        "--wait-timeout",
        type=float,
        default=None,
        help="Seconds to wait for server /health readiness (default: 420 for maya2/parler, 180 otherwise)",
    )
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="Stop a running temporary TTS server")
    p_stop.add_argument("name", help="Model name in registry")
    p_stop.add_argument("--force", action="store_true", help="Send SIGKILL instead of SIGTERM")
    p_stop.set_defaults(func=cmd_stop)

    p_remove = sub.add_parser("remove", help="Stop and remove an installed model")
    p_remove.add_argument("name", help="Model name in registry")
    p_remove.set_defaults(func=cmd_remove)

    p_info = sub.add_parser("info", help="Show detailed model info")
    p_info.add_argument("name", help="Model name in registry")
    p_info.set_defaults(func=cmd_info)

    p_voice = sub.add_parser("voice", help="Manage OmniVoice speaker profiles (audition, save, import, list, remove)")
    vsub = p_voice.add_subparsers(dest="voice_command", required=True)

    p_va = vsub.add_parser("audition", help="Generate candidate voices from an instruct description")
    p_va.add_argument("profile_id", help="Profile ID (lowercase letters, digits, '-', '_')")
    p_va.add_argument("--instruct", required=True, help="Voice design instruct (e.g. 'female, middle-aged, indian accent')")
    p_va.add_argument("--text", required=True, help="Sample sentence (ideally in profile's main language)")
    p_va.add_argument("--candidates", type=int, default=4, help="Number of candidates to generate")
    p_va.add_argument("--language", default=None, help="Optional language code for audition")
    p_va.set_defaults(func=cmd_voice_audition)

    p_vs = vsub.add_parser("save", help="Lock in an auditioned candidate as a voice profile")
    p_vs.add_argument("profile_id", help="Profile ID")
    p_vs.add_argument("--pick", type=int, required=True, help="Candidate index (1..N)")
    p_vs.add_argument("--language", required=True, help="Primary language code (e.g. ml, en)")
    p_vs.add_argument("--gender", default="unknown", help="Gender label (female/male/unknown)")
    p_vs.add_argument("--name", default=None, help="Display name")
    p_vs.add_argument("--text", default=None, help="Override reference transcript")
    p_vs.set_defaults(func=cmd_voice_save)

    p_vi = vsub.add_parser("import", help="Import a recorded WAV (with speaker consent) as a voice profile")
    p_vi.add_argument("profile_id", help="Profile ID")
    p_vi.add_argument("--wav", required=True, help="Path to source WAV file")
    p_vi.add_argument("--text", required=True, help="Exact transcript of the WAV file")
    p_vi.add_argument("--language", required=True, help="Primary language code (e.g. ml, en)")
    p_vi.add_argument("--gender", default="unknown", help="Gender label (female/male/unknown)")
    p_vi.add_argument("--name", default=None, help="Display name")
    p_vi.set_defaults(func=cmd_voice_import)

    p_vl = vsub.add_parser("list", help="List saved voice profiles")
    p_vl.set_defaults(func=cmd_voice_list)

    p_vr = vsub.add_parser("remove", help="Remove a saved voice profile")
    p_vr.add_argument("profile_id", help="Profile ID")
    p_vr.set_defaults(func=cmd_voice_remove)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
