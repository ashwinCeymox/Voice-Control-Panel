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
        if not info["is_pytorch"] and not pt_match:
            print("ERROR: No PyTorch weights (.safetensors/.bin/.pt) found in repository.")
            return 1
        target_dir = MODELS_ROOT / model_name
        languages = (
            [x.strip() for x in args.languages.split(",") if x.strip()]
            if args.languages
            else info["languages"]
        )
        registry = _load_registry()
        registry[model_name] = {
            "repo_id": repo_id,
            "hf_repo": repo_id,
            "backend": "pytorch",
            "model_type": model_type or "pytorch",
            "pip_package": pt_match[1]["pip_package"] if pt_match else "",
            "sample_rate": pt_match[1]["sample_rate"] if pt_match else 24000,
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
    target_name = args.name
    entry = registry.get(target_name)
    requested_backend = getattr(args, "backend", "auto")

    if not entry:
        pt_match = resolve_pytorch_model(target_name)
        if pt_match is not None:
            pt_name, pt_cfg = pt_match
            target_name = pt_name
            entry = registry.get(target_name) or {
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
                "model_type": short.lower(),
                "pip_package": "",
                "sample_rate": 24000,
                "model_dir": str(MODELS_ROOT / short),
                "languages": [],
                "license": "unknown",
                "size_mb": 0,
                "port": None,
                "pid": None,
                "status": "stopped",
                "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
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
        requested_engine = getattr(args, "engine", None)
        engine_source = (
            requested_engine
            or os.environ.get("OMNIVOICE_ENGINE")
            or entry.get("engine_source")
            or "pypi"
        ).strip().lower()
        if (entry.get("model_type") or "omnivoice") == "omnivoice":
            engine_source, _ = resolve_omnivoice_engine(engine_source)
            entry["engine_source"] = engine_source
        cmd = [
            sys.executable,
            "-m",
            "tools.load_tts.backends.pytorch_server",
            "--model-name",
            target_name,
            "--hf-repo",
            entry.get("hf_repo") or entry["repo_id"],
            "--backend",
            entry.get("model_type") or "omnivoice",
            "--pip-package",
            entry.get("pip_package") or "",
            "--engine-source",
            engine_source,
            "--sample-rate",
            str(entry.get("sample_rate") or 24000),
            "--port",
            str(port),
        ]
        wait_s = 180.0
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
    entry = registry.get(args.name)
    if not entry:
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
    print(f"Stopped {args.name} (was on :{old_port})")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    registry = _load_registry()
    entry = registry.get(args.name)
    if not entry:
        print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
        return 1

    if entry.get("status") == "running" and _is_pid_alive(entry.get("pid")):
        stop_args = argparse.Namespace(name=args.name, force=False)
        cmd_stop(stop_args)
        registry = _load_registry()
        entry = registry.get(args.name, entry)

    model_dir = Path(entry.get("model_dir", MODELS_ROOT / args.name))
    if model_dir.exists():
        shutil.rmtree(model_dir)
    log_path = MODELS_ROOT / f"{args.name}.log"
    if log_path.exists():
        log_path.unlink()

    registry.pop(args.name, None)
    _save_registry(registry)
    print(f"Removed {args.name}")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    registry = _load_registry()
    entry = registry.get(args.name)
    if not entry:
        print(f"ERROR: Model '{args.name}' not found in {REGISTRY_PATH}.")
        return 1

    status = entry.get("status", "stopped")
    pid = entry.get("pid")
    if status == "running" and not _is_pid_alive(pid):
        status = "stopped"

    print(f"Name      : {args.name}")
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

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
