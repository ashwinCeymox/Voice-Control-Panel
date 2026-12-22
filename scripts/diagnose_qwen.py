#!/usr/bin/env python3
"""Read-only diagnostic script for Qwen TTS on local-tts + gateway.

Usage (from repo root):
    python scripts/diagnose_qwen.py
"""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

KOKORO_VOICE_PREFIXES = ("af_", "am_", "bf_", "bm_")
LOG_ERROR_RE = re.compile(r"Traceback|Error|OSError|EntryNotFound|qwen", re.IGNORECASE)


def parse_torch_version(torch_ver: str) -> Tuple[str, str]:
    """Split '2.10.0+cu128' into ('2.10.0', 'cu128'); returns (base, '') if no suffix."""
    raw = (torch_ver or "").strip()
    if "+" in raw:
        base, tag = raw.split("+", 1)
        return base.strip(), tag.strip()
    return raw, ""


def build_torchaudio_fix_cmd(pip_cmd: str, torch_ver: str) -> str:
    """Build exact --no-deps --force-reinstall command matching the venv's torch."""
    base, cu_tag = parse_torch_version(torch_ver)
    if not base:
        return f"{pip_cmd} install --no-deps --force-reinstall torchaudio==<torch_version>"
    cmd = f"{pip_cmd} install --no-deps --force-reinstall torchaudio=={base}"
    if cu_tag:
        cmd += f" --index-url https://download.pytorch.org/whl/{cu_tag}"
    return cmd


def is_torchaudio_import_failure(output: str) -> bool:
    """Return True if an import traceback was caused by torchaudio / libtorchaudio."""
    lower = (output or "").lower()
    return "libtorchaudio" in lower or "torchaudio" in lower


def has_kokoro_default_in_models_py(source: str) -> bool:
    """Return True if TTSRequest.model_id in models.py defaults to 'kokoro'."""
    m = re.search(r"class\s+TTSRequest\b[\s\S]*?(?=\nclass\s|\Z)", source)
    if not m:
        return False
    class_body = m.group(0)
    return bool(re.search(r"model_id\s*:\s*str\s*=\s*[\"']kokoro[\"']", class_body))


def parse_local_tts_ports(ps_output: str) -> List[Tuple[int, int]]:
    """Parse `ps -eo pid,args` output and return [(pid, port), ...] for local-tts servers."""
    found: List[Tuple[int, int]] = []
    for raw_line in ps_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "local-tts" not in line and "local_tts" not in line:
            continue
        if "server" not in line:
            continue
        parts = line.split(None, 1)
        if not parts or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        port_match = re.search(r"--port(?:\s+|=)(\d+)", line)
        port = int(port_match.group(1)) if port_match else 8880
        found.append((pid, port))
    return found


def find_kokoro_voice_prefixes(voice_ids: List[str]) -> List[str]:
    """Return any voice IDs that start with Kokoro prefixes (af_, am_, bf_, bm_)."""
    return [vid for vid in voice_ids if vid.lower().startswith(KOKORO_VOICE_PREFIXES)]


def _http_get_json(url: str, headers: Optional[Dict[str, str]] = None, timeout_s: float = 5.0) -> Tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)


def main() -> int:
    local_tts_root = Path(os.environ.get("LOCAL_TTS_ROOT", "/agent/local-tts"))
    models_py = local_tts_root / "src" / "local_tts" / "server" / "models.py"
    venv_python = local_tts_root / ".venv" / "bin" / "python"
    venv_pip = local_tts_root / ".venv" / "bin" / "pip"

    counts = {"PASS": 0, "FAIL": 0, "WARN": 0, "SKIP": 0}
    ordered_fixes: List[Tuple[int, str]] = []  # (priority, command)

    def record(idx: int, status: str, label: str, detail: str = "", fix: str = "", priority: int = 99) -> None:
        counts[status] += 1
        msg = f"[{status:<4}] #{idx:02d} {label}"
        if detail:
            msg += f" — {detail}"
        print(msg)
        if fix:
            print(f"       Fix: {fix}")
            if status == "FAIL":
                ordered_fixes.append((priority, fix))

    # 1. local-tts code present
    if models_py.is_file():
        record(1, "PASS", "local-tts code present", str(models_py))
    else:
        record(
            1,
            "FAIL",
            "local-tts code present",
            f"missing {models_py}",
            fix=f"Ensure local-tts is cloned at {local_tts_root} (or set LOCAL_TTS_ROOT)",
            priority=10,
        )

    # 2. No "kokoro" default on model_id
    if models_py.is_file():
        src = models_py.read_text(encoding="utf-8", errors="replace")
        if has_kokoro_default_in_models_py(src):
            record(
                2,
                "FAIL",
                "TTSRequest.model_id has no 'kokoro' default",
                "model_id defaults to 'kokoro'",
                fix=f"sed -i 's/model_id: str = \"kokoro\"/model_id: str/' {models_py}",
                priority=30,
            )
        else:
            record(2, "PASS", "TTSRequest.model_id has no 'kokoro' default")
    else:
        record(2, "SKIP", "TTSRequest.model_id has no 'kokoro' default", "models.py missing")

    # 3. local-tts venv exists
    venv_ok = venv_python.is_file()
    if venv_ok:
        record(3, "PASS", "local-tts venv exists", str(venv_python))
    else:
        record(3, "FAIL", "local-tts venv exists", f"missing {venv_python}", priority=5)

    # 4. qwen_tts importable in local-tts venv
    qwen_import_ok = False
    if venv_ok:
        r4 = subprocess.run([str(venv_python), "-c", "import qwen_tts"], capture_output=True, text=True)
        if r4.returncode == 0:
            qwen_import_ok = True
            record(4, "PASS", "qwen_tts importable in local-tts venv")
        else:
            full_err = (r4.stderr or r4.stdout or "").strip()
            err_line = full_err.splitlines()[-1:] or ["import failed"]
            if is_torchaudio_import_failure(full_err):
                r_tv = subprocess.run(
                    [str(venv_python), "-c", "import torch; print(torch.__version__)"],
                    capture_output=True,
                    text=True,
                )
                tv = (r_tv.stdout or "").strip() if r_tv.returncode == 0 else ""
                record(
                    4,
                    "FAIL",
                    "qwen_tts importable in local-tts venv",
                    f"blocked by torchaudio ({err_line[0]})",
                    fix=build_torchaudio_fix_cmd(str(venv_pip), tv),
                    priority=20,
                )
            else:
                record(
                    4,
                    "FAIL",
                    "qwen_tts importable in local-tts venv",
                    err_line[0],
                    fix=f"{venv_pip} install qwen_tts",
                    priority=10,
                )
    else:
        record(4, "SKIP", "qwen_tts importable in local-tts venv", "venv missing")

    # 5 & 6. torchaudio loads + torch/torchaudio version match
    torchaudio_ok = False
    torch_ver = ""
    ta_ver = ""
    if venv_ok:
        r5 = subprocess.run(
            [str(venv_python), "-c", "import torch, torchaudio; print(torch.__version__, torchaudio.__version__)"],
            capture_output=True,
            text=True,
        )
        if r5.returncode == 0:
            torchaudio_ok = True
            parts = (r5.stdout or "").strip().split()
            torch_ver = parts[0] if len(parts) > 0 else "unknown"
            ta_ver = parts[1] if len(parts) > 1 else "unknown"
            record(5, "PASS", "torchaudio loads in local-tts venv", f"torch={torch_ver}, torchaudio={ta_ver}")
            if torch_ver == ta_ver:
                record(6, "PASS", "torch / torchaudio versions match", torch_ver)
            else:
                record(
                    6,
                    "WARN",
                    "torch / torchaudio versions match",
                    f"torch={torch_ver} vs torchaudio={ta_ver}",
                    fix=build_torchaudio_fix_cmd(str(venv_pip), torch_ver),
                )
        else:
            err_lines = (r5.stderr or r5.stdout or "").strip().splitlines()
            last_err = err_lines[-1] if err_lines else "import torchaudio failed"
            r_tv = subprocess.run(
                [str(venv_python), "-c", "import torch; print(torch.__version__)"],
                capture_output=True,
                text=True,
            )
            tv = (r_tv.stdout or "").strip() if r_tv.returncode == 0 else ""
            record(
                5,
                "FAIL",
                "torchaudio loads in local-tts venv",
                last_err,
                fix=build_torchaudio_fix_cmd(str(venv_pip), tv),
                priority=20,
            )
            record(6, "SKIP", "torch / torchaudio versions match", "torchaudio failed to load")
    else:
        record(5, "SKIP", "torchaudio loads in local-tts venv", "venv missing")
        record(6, "SKIP", "torch / torchaudio versions match", "venv missing")

    # 7. Which ports local-tts is on (ps -eo pid,args, read-only)
    start_cmd = f"{local_tts_root}/.venv/bin/local-tts server --host 127.0.0.1 --port 8880"
    try:
        ps_res = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True)
        port_list = parse_local_tts_ports(ps_res.stdout or "")
        ports_only = [p for _, p in port_list]
        if 8880 in ports_only:
            record(7, "PASS", "local-tts process listening on 8880", f"entries={port_list}")
        elif port_list:
            record(
                7,
                "WARN",
                "local-tts process port check",
                f"running on {ports_only} (gateway expects 8880)",
                fix=start_cmd,
            )
        else:
            record(7, "FAIL", "local-tts process running on 8880", "no local-tts server process found", fix=start_cmd, priority=40)
    except Exception as exc:
        record(7, "SKIP", "local-tts process port check", f"ps unavailable ({exc})")

    # 8. local-tts answers on 8880
    models_8880: List[Dict[str, Any]] = []
    server_up = False
    try:
        st, data = _http_get_json("http://127.0.0.1:8880/v1/models")
        if st == 200:
            server_up = True
            models_8880 = data if isinstance(data, list) else data.get("models", [])
            record(8, "PASS", "local-tts answers on 8880", f"{len(models_8880)} models")
        else:
            record(8, "FAIL", "local-tts answers on 8880", f"HTTP {st}", fix=start_cmd, priority=40)
    except Exception as exc:
        record(8, "FAIL", "local-tts answers on 8880", str(exc), fix=start_cmd, priority=40)

    # 9. Qwen engine registered
    if server_up:
        mids = [str(m.get("model_id") or m.get("id") or "") for m in models_8880]
        if "qwen" in mids:
            record(9, "PASS", "Qwen engine registered", f"models={mids}")
        else:
            record(9, "FAIL", "Qwen engine registered", f"found={mids} (missing 'qwen')", priority=40)
    else:
        record(9, "SKIP", "Qwen engine registered", "port 8880 unreachable")

    # 10. Qwen voices
    if server_up:
        try:
            _, vdata = _http_get_json("http://127.0.0.1:8880/v1/voices?model_id=qwen")
            vlist = vdata if isinstance(vdata, list) else vdata.get("voices", [])
            vids = [str(v.get("voice_id") or v.get("id") or "") for v in vlist]
            kokoro_hits = find_kokoro_voice_prefixes(vids)
            if "ryan" in vids and not kokoro_hits:
                record(10, "PASS", "Qwen voices returned", f"{len(vids)} voices (includes 'ryan')")
            else:
                record(
                    10,
                    "FAIL",
                    "Qwen voices returned",
                    f"kokoro_prefixes={kokoro_hits}, sample={vids[:5]}",
                    priority=35,
                )
        except Exception as exc:
            record(10, "FAIL", "Qwen voices returned", str(exc), priority=35)
    else:
        record(10, "SKIP", "Qwen voices returned", "port 8880 unreachable")

    # 11. End-to-end synthesis (raw headerless PCM, check byte count > 10,000)
    if server_up:
        synth_url = "http://127.0.0.1:8880/v1/text-to-speech/ryan/stream"
        req = urllib.request.Request(
            synth_url,
            data=json.dumps({"text": "Hello from Qwen", "model_id": "qwen"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        http_status: Optional[int] = None
        total_bytes = 0
        try:
            with urllib.request.urlopen(req, timeout=180.0) as resp:
                http_status = resp.status
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
            if total_bytes > 10_000:
                record(11, "PASS", "Qwen end-to-end synthesis", f"HTTP {http_status}, {total_bytes} PCM bytes")
            else:
                hint = (
                    "See check #4/#5 fixes above"
                    if (not qwen_import_ok or not torchaudio_ok)
                    else "Check local-tts log (check #12)"
                )
                record(11, "FAIL", "Qwen end-to-end synthesis", f"HTTP {http_status}, only {total_bytes} bytes ({hint})", priority=50)
        except urllib.error.HTTPError as exc:
            record(11, "FAIL", "Qwen end-to-end synthesis", f"HTTP {exc.code}, {total_bytes} bytes: {exc}", priority=50)
        except Exception as exc:
            hint = (
                "See check #4/#5 fixes above"
                if (not qwen_import_ok or not torchaudio_ok)
                else "Check local-tts log (check #12)"
            )
            record(
                11,
                "FAIL",
                "Qwen end-to-end synthesis",
                f"HTTP {http_status or 'n/a'}, {total_bytes} bytes, {type(exc).__name__}: {exc} ({hint})",
                priority=50,
            )
    else:
        record(11, "SKIP", "Qwen end-to-end synthesis", "port 8880 unreachable")

    # 12. Recent errors in local-tts log
    log_candidates = [Path("logs/local-tts.log"), *[Path(p) for p in sorted(glob.glob("/tmp/local-tts-*.log"))]]
    existing_logs = [p for p in log_candidates if p.is_file()]
    if existing_logs:
        matched_lines: List[str] = []
        for lp in existing_logs:
            for ln in lp.read_text(encoding="utf-8", errors="replace").splitlines():
                if LOG_ERROR_RE.search(ln):
                    matched_lines.append(f"{lp}: {ln}")
        record(12, "PASS", "local-tts log inspected", f"{len(matched_lines)} matching error/qwen lines")
        for ln in matched_lines[-15:]:
            print(f"       {ln}")
    else:
        record(12, "SKIP", "local-tts log inspected", "no logs/local-tts.log or /tmp/local-tts-*.log found")

    # 13. Gateway sees Qwen (optional, requires VCP_API_KEY; never print key)
    api_key = os.environ.get("VCP_API_KEY", "").strip()
    if api_key:
        try:
            st, gdata = _http_get_json(
                "http://127.0.0.1:8000/v1/tts/models",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            gmodels = gdata.get("models", []) if isinstance(gdata, dict) else []
            q_entry = next((m for m in gmodels if m.get("id") == "qwen"), None)
            if st == 200 and q_entry and len(q_entry.get("languages") or []) == 13:
                record(13, "PASS", "Gateway sees Qwen with 13 languages")
            else:
                record(13, "FAIL", "Gateway sees Qwen with 13 languages", f"qwen_entry={q_entry}", priority=60)
        except Exception as exc:
            record(13, "FAIL", "Gateway sees Qwen with 13 languages", str(exc), priority=60)
    else:
        record(13, "SKIP", "Gateway sees Qwen with 13 languages", "set VCP_API_KEY to enable")

    # Summary
    print("\n--- Summary ---")
    print(f"PASS={counts['PASS']}  FAIL={counts['FAIL']}  WARN={counts['WARN']}  SKIP={counts['SKIP']}")
    if ordered_fixes:
        print("\nRun fixes in order:")
        seen_cmds = set()
        for _, cmd in sorted(ordered_fixes, key=lambda x: x[0]):
            if cmd not in seen_cmds:
                seen_cmds.add(cmd)
                print(f"  {cmd}")

    if counts["FAIL"] == 0:
        print("\nQwen TTS: WORKING")
        return 0
    print(f"\nQwen TTS: BROKEN — {counts['FAIL']} issues")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
