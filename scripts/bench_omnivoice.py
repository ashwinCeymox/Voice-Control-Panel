#!/usr/bin/env python3
"""A/B benchmark script for OmniVoice PyPI vs pinned fork engines.

Usage (from repo root):
    python scripts/bench_omnivoice.py pypi
    python scripts/bench_omnivoice.py fork
    python scripts/bench_omnivoice.py compare
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.request

REGISTRY_PATH = Path("models/tts/registry.json")
BENCH_DIR = Path("/tmp/ov_bench")

PROMPTS: Dict[str, str] = {
    "en": "This is a benchmark sentence for measuring text to speech generation latency.",
    "ml": "\u0d28\u0d2e\u0d38\u0d4d\u0d15\u0d3e\u0d30\u0d02, \u0d07\u0d24\u0d4d \u0d12\u0d30\u0d41 \u0d2a\u0d30\u0d40\u0d15\u0d4d\u0d37\u0d23\u0d2e\u0d3e\u0d23\u0d4d.",
}

LOG_PATTERN = re.compile(r"OmniVoice engine:|pip check|prewarm|flex|Traceback")


def load_registry(path: Path = REGISTRY_PATH) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def find_omnivoice_entry(
    registry: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Find the OmniVoice entry in registry.json case-insensitively."""
    for name, entry in registry.items():
        if name.strip().lower() == "omnivoice":
            return name, entry
    for name, entry in registry.items():
        repo = str(entry.get("hf_repo") or entry.get("repo_id") or "").lower()
        mtype = str(entry.get("model_type") or "").lower()
        if "omnivoice" in name.lower() or "omnivoice" in repo or mtype == "omnivoice":
            return name, entry
    return None, None


def _run_load_tts(args: List[str]) -> int:
    cmd = [sys.executable, "-m", "tools.load_tts", *args]
    res = subprocess.run(cmd, check=False)
    return int(res.returncode)


def _poll_health(port: int, timeout_s: float = 240.0) -> Dict[str, Any]:
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3.0) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2.0)
    raise RuntimeError(f"Health check on :{port} did not return 200 within {int(timeout_s)}s ({last_err})")


def _synthesize_wav(port: int, text: str, timeout_s: float = 300.0) -> Tuple[bytes, float]:
    url = f"http://127.0.0.1:{port}/v1/audio/speech"
    body = json.dumps({"input": text, "voice": "auto", "response_format": "wav"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        data = resp.read()
    elapsed = time.monotonic() - t0
    return data, elapsed


def run_engine_benchmark(engine: str) -> int:
    registry = load_registry()
    reg_name, entry = find_omnivoice_entry(registry)
    if not reg_name or not entry:
        print(
            "ERROR: OmniVoice is not registered in models/tts/registry.json.\n"
            "Register it first with:\n"
            "  python -m tools.load_tts add k2-fsa/OmniVoice --backend pytorch -y"
        )
        return 1

    print(f"Stopping {reg_name} (if running)...")
    _run_load_tts(["stop", reg_name])

    print(f"Starting {reg_name} with --engine {engine}...")
    rc = _run_load_tts(["start", reg_name, "--engine", engine])
    if rc != 0:
        print(f"ERROR: load-tts start failed with exit code {rc}")
        return rc

    registry = load_registry()
    _, entry = find_omnivoice_entry(registry)
    port = int((entry or {}).get("port") or 0)
    if port <= 0:
        print(f"ERROR: Could not determine port for {reg_name} from {REGISTRY_PATH}")
        return 1

    print(f"Polling http://127.0.0.1:{port}/health (up to 240s)...")
    health = _poll_health(port, timeout_s=240.0)
    print("Health:", json.dumps(health, indent=2))

    actual_source = str(health.get("engine_source") or "")
    if actual_source != engine:
        print(
            f"WARNING / ERROR: Requested engine={engine!r}, but /health reports engine_source={actual_source!r}!\n"
            "Aborting benchmark so wrong-engine numbers are not recorded."
        )
        return 1

    BENCH_DIR.mkdir(parents=True, exist_ok=True)
    summary: Dict[str, Any] = {
        "engine_source": actual_source,
        "attn_implementation": health.get("attn_implementation", "unknown"),
        "registry_name": reg_name,
        "port": port,
        "languages": {},
    }

    for lang, text in PROMPTS.items():
        print(f"\n[{engine}] Warmup ({lang})...")
        try:
            _, warm_s = _synthesize_wav(port, text, timeout_s=300.0)
            print(f"[{engine}] Warmup ({lang}) done in {warm_s:.3f}s")
        except Exception as exc:
            print(f"[{engine}] Warmup ({lang}) failed: {exc}")

        runs_sec: List[float] = []
        wav_sizes: List[int] = []
        errors: List[str] = []

        for i in range(1, 6):
            out_wav = BENCH_DIR / f"{engine}_{lang}_{i}.wav"
            try:
                wav_bytes, elapsed = _synthesize_wav(port, text, timeout_s=300.0)
                out_wav.write_bytes(wav_bytes)
                runs_sec.append(round(elapsed, 4))
                wav_sizes.append(len(wav_bytes))
                print(f"[{engine}] {lang} run {i}/5: {elapsed:.3f}s ({len(wav_bytes)} bytes) -> {out_wav}")
            except Exception as exc:
                err_msg = f"run {i}: {type(exc).__name__}: {exc}"
                errors.append(err_msg)
                print(f"[{engine}] {lang} run {i}/5 FAILED: {err_msg}")

        lang_stats: Dict[str, Any] = {
            "runs_sec": runs_sec,
            "errors": errors,
            "median_sec": round(statistics.median(runs_sec), 4) if runs_sec else None,
            "min_sec": round(min(runs_sec), 4) if runs_sec else None,
            "max_sec": round(max(runs_sec), 4) if runs_sec else None,
            "mean_wav_bytes": round(statistics.mean(wav_sizes), 1) if wav_sizes else 0.0,
        }
        summary["languages"][lang] = lang_stats

    summary_path = BENCH_DIR / f"{engine}_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved summary to {summary_path}")
    print(json.dumps(summary, indent=2))
    return 0


def compute_compare_verdict(
    pypi_summary: Dict[str, Any],
    fork_summary: Dict[str, Any],
) -> Tuple[str, List[Dict[str, Any]], List[str]]:
    """Compute comparison rows, overall verdict, and warnings from two summaries."""
    rows: List[Dict[str, Any]] = []
    warnings: List[str] = []
    speedups: List[float] = []

    if fork_summary.get("attn_implementation") != "flex_attention":
        warnings.append(
            f"NOTE: fork attn_implementation is {fork_summary.get('attn_implementation')!r}, "
            "not 'flex_attention' — the fork's main speedup was NOT active."
        )

    all_langs = list(dict.fromkeys([
        *(pypi_summary.get("languages") or {}).keys(),
        *(fork_summary.get("languages") or {}).keys(),
    ]))

    for lang in all_langs:
        p_med = ((pypi_summary.get("languages") or {}).get(lang) or {}).get("median_sec")
        f_med = ((fork_summary.get("languages") or {}).get(lang) or {}).get("median_sec")
        change_pct: Optional[float] = None
        if p_med and f_med and p_med > 0:
            speedup = (p_med - f_med) / p_med
            speedups.append(speedup)
            change_pct = round(-speedup * 100.0, 2)  # negative = faster
        rows.append(
            {
                "language": lang,
                "pypi_median": p_med,
                "fork_median": f_med,
                "change_pct": change_pct,
            }
        )

    if len(speedups) < 2:
        verdict = "keep pypi (incomplete benchmark data)"
    elif all(s >= 0.20 for s in speedups):
        verdict = "fork wins (fork >=20% faster on both languages)"
    elif any(s < 0 for s in speedups):
        verdict = "keep pypi (fork is slower on at least one language)"
    elif all(abs(s) < 0.10 for s in speedups):
        verdict = "noise, keep pypi (<10% difference)"
    else:
        verdict = "keep pypi (did not reach >=20% speedup on both languages)"

    return verdict, rows, warnings


def run_compare() -> int:
    pypi_path = BENCH_DIR / "pypi_summary.json"
    fork_path = BENCH_DIR / "fork_summary.json"
    if not pypi_path.is_file() or not fork_path.is_file():
        print(
            f"ERROR: Missing benchmark summaries in {BENCH_DIR}.\n"
            "Run both:\n"
            "  python scripts/bench_omnivoice.py pypi\n"
            "  python scripts/bench_omnivoice.py fork"
        )
        return 1

    pypi_summary = json.loads(pypi_path.read_text(encoding="utf-8"))
    fork_summary = json.loads(fork_path.read_text(encoding="utf-8"))
    verdict, rows, warnings = compute_compare_verdict(pypi_summary, fork_summary)

    print(f"{'language':<10} | {'pypi median':<12} | {'fork median':<12} | {'change %'}")
    print("-" * 52)
    for r in rows:
        p_str = f"{r['pypi_median']:.3f}s" if r["pypi_median"] is not None else "n/a"
        f_str = f"{r['fork_median']:.3f}s" if r["fork_median"] is not None else "n/a"
        c_str = f"{r['change_pct']:+.2f}%" if r["change_pct"] is not None else "n/a"
        print(f"{r['language']:<10} | {p_str:<12} | {f_str:<12} | {c_str}")

    print(f"\nVerdict: {verdict}")
    for w in warnings:
        print(w)

    reg_name = fork_summary.get("registry_name") or pypi_summary.get("registry_name") or "OmniVoice"
    log_path = Path("models/tts") / f"{reg_name}.log"
    if log_path.is_file():
        lines = [
            ln for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if LOG_PATTERN.search(ln)
        ]
        if lines:
            print(f"\nLast relevant lines from {log_path}:")
            for ln in lines[-20:]:
                print(" ", ln)

    print(
        "\nReminder: the last started engine is saved in models/tts/registry.json and persists.\n"
        f"To switch back to pypi:\n  python -m tools.load_tts stop {reg_name} && python -m tools.load_tts start {reg_name} --engine pypi"
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark OmniVoice PyPI vs fork")
    parser.add_argument("mode", choices=["pypi", "fork", "compare"])
    args = parser.parse_args(argv)
    if args.mode == "compare":
        return run_compare()
    return run_engine_benchmark(args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
