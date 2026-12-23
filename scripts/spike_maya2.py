#!/usr/bin/env python3
"""
Phase 1 Spike: Evaluate Maya 2 Native (MayaResearch/maya2-native v1.0 / Maya3TTS) on A40.

Run ONLY with the isolated Maya 2 venv:
    /agent/maya2/.venv/bin/python scripts/spike_maya2.py

Generates 24 kHz mono WAVs into /tmp/maya2_spike/, runs a 5-way concurrent streaming
probe, and copies WAVs to frontend/dist/_spike/ with index.txt for remote listening.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import statistics
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

SAMPLE_RATE = 24000
DEFAULT_MODEL = "maya-research/maya2-native"
DEFAULT_OUT_DIR = "/tmp/maya2_spike"
REPO_ROOT = Path(__file__).resolve().parent.parent
REF_DIR = REPO_ROOT / "models" / "tts" / "voices" / "female_young_adult"

# Malayalam / Hindi text stored as ASCII-safe \u escapes
ML_GREETING_QUESTION = (
    "\u0d28\u0d2e\u0d38\u0d4d\u0d15\u0d3e\u0d30\u0d02, "
    "\u0d07\u0d28\u0d4d\u0d28\u0d24\u0d4d\u0d24\u0d46 \u0d05\u0d2d\u0d3f\u0d2e\u0d41\u0d16\u0d24\u0d4d\u0d24\u0d3f\u0d32\u0d47\u0d15\u0d4d\u0d15\u0d4d "
    "\u0d38\u0d4d\u0d35\u0d3e\u0d17\u0d24\u0d02. "
    "\u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 \u0d2e\u0d41\u0d7b "
    "\u0d1c\u0d4b\u0d32\u0d3f\u0d2f\u0d46\u0d15\u0d4d\u0d15\u0d41\u0d31\u0d3f\u0d1a\u0d4d\u0d1a\u0d4d "
    "\u0d15\u0d41\u0d31\u0d1a\u0d4d\u0d1a\u0d4d \u0d2a\u0d31\u0d2f\u0d3e\u0d2e\u0d4b?"
)

HI_INTERVIEW_QUESTION = (
    "\u0928\u092e\u0938\u094d\u0924\u0947, \u0906\u091c \u0915\u0947 "
    "\u0907\u0902\u091f\u0930\u0935\u094d\u092f\u0942 \u092e\u0947\u0902 \u0906\u092a\u0915\u093e "
    "\u0938\u094d\u0935\u093e\u0917\u0924 \u0939\u0948\u0964 "
    "\u0915\u0943\u092a\u092f\u093e \u0905\u092a\u0928\u0947 \u092a\u093f\u091b\u0932\u0947 "
    "\u0915\u093e\u092e \u0915\u0947 \u0905\u0928\u0941\u092d\u0935 \u0915\u0947 \u092c\u093e\u0930\u0947 \u092e\u0947\u0902 "
    "\u092c\u0924\u093e\u090f\u0902\u0964"
)

EN_INTERVIEW_QUESTION = (
    "Hello, welcome to today's interview. Could you tell me about your previous work experience?"
)

ML_CODEMIXED = (
    "\u0d28\u0d3f\u0d19\u0d4d\u0d19\u0d33\u0d41\u0d1f\u0d46 previous experience-\u0d02, "
    "\u0d08 interview-\u0d28\u0d41 \u0d36\u0d47\u0d37\u0d02 expected salary "
    "\u0d0e\u0d24\u0d4d\u0d30\u0d2f\u0d3e\u0d23\u0d46\u0d28\u0d4d\u0d28\u0d41\u0d02 "
    "\u0d2a\u0d31\u0d2f\u0d3e\u0d2e\u0d4b?"
)

ML_SHORT = "\u0d36\u0d30\u0d3f."


def gpu_memory_str() -> str:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader"],
            text=True,
            timeout=5,
        )
        return out.strip().replace("\n", " | ")
    except Exception:
        return "unavailable"


def save_pcm16_wav(path: Path, chunks: List[np.ndarray]) -> float:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, dtype=np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm.tobytes())
    return len(pcm) / float(SAMPLE_RATE)


def stream_one(
    tts,
    text: str,
    lang: str,
    voice: Optional[str] = None,
    ref_audio: Optional[str] = None,
    ref_text: Optional[str] = None,
    ref_lang: Optional[str] = None,
) -> Tuple[List[np.ndarray], float, float, float, float]:
    """Stream one utterance via tts.stream() and return (chunks, ttfa_ms, total_ms, audio_s, rtf)."""
    chunks: List[np.ndarray] = []
    t0 = time.perf_counter()
    ttfa_ms: Optional[float] = None
    info: Dict = {}

    kwargs = {"lang": lang, "normalize": True, "info": info}
    if ref_audio is not None:
        kwargs["ref_audio"] = ref_audio
        kwargs["ref_text"] = ref_text
        kwargs["ref_lang"] = ref_lang
    else:
        kwargs["voice"] = voice

    for pcm in tts.stream(text, **kwargs):
        if ttfa_ms is None:
            ttfa_ms = (time.perf_counter() - t0) * 1000.0
        chunks.append(np.asarray(pcm, dtype=np.int16))

    total_ms = (time.perf_counter() - t0) * 1000.0
    total_samples = sum(len(c) for c in chunks)
    audio_s = total_samples / float(SAMPLE_RATE)
    rtf = (total_ms / 1000.0) / audio_s if audio_s > 0 else float("inf")
    return chunks, (ttfa_ms if ttfa_ms is not None else total_ms), total_ms, audio_s, rtf


def main() -> int:
    parser = argparse.ArgumentParser(description="Maya 2 Native (Maya3TTS) Phase 1 Spike")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--max-seats", type=int, default=8)
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    args = parser.parse_args()

    try:
        from maya3 import Maya3TTS
    except ImportError as exc:
        print(
            f"ERROR: Could not import maya3 ({exc}). "
            "Run with /agent/maya2/.venv/bin/python after scripts/setup_maya2_spike.sh",
            file=sys.stderr,
        )
        return 1

    print(f"GPU memory before load: {gpu_memory_str()}")
    t_load = time.perf_counter()
    tts = Maya3TTS.from_pretrained(args.model, max_seats=args.max_seats)
    print(f"Loaded {args.model} (max_seats={args.max_seats}) in {time.perf_counter() - t_load:.2f}s")
    print(f"GPU memory after load : {gpu_memory_str()}")

    # List built-in voices and metadata
    print("\n=== Built-in Voices ===")
    female_voice = None
    male_voice = None
    for vid in sorted(tts.voices):
        v = tts.engine.registry.get(vid)
        meta = getattr(v, "meta", {}) or {}
        gender = meta.get("gender", "?")
        age = meta.get("age", "?")
        langs = meta.get("languages", meta.get("langs", "?"))
        desc = meta.get("description", "")
        print(f"  - {vid:12s} | gender={gender:7s} | age={age:7s} | langs={langs} | {desc}")
        if female_voice is None and str(gender).lower() == "female":
            female_voice = vid
        if male_voice is None and str(gender).lower() == "male":
            male_voice = vid

    female_voice = "Ahana" if "Ahana" in tts.voices else (female_voice or "plain")
    male_voice = "Siddhant" if "Siddhant" in tts.voices else (male_voice or "plain")
    print(f"\nSelected voices -> female={female_voice}, male={male_voice}")

    # Warmup
    print("Running warmup stream...")
    _ = stream_one(tts, "Hello.", lang="en", voice=female_voice)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    clips = [
        ("01_ml_female.wav", "ml", ML_GREETING_QUESTION, {"voice": female_voice}),
        ("02_ml_male.wav", "ml", ML_GREETING_QUESTION, {"voice": male_voice}),
        ("03_hi_female.wav", "hi", HI_INTERVIEW_QUESTION, {"voice": female_voice}),
        ("04_en_female.wav", "en", EN_INTERVIEW_QUESTION, {"voice": female_voice}),
        ("05_ml_codemixed.wav", "ml", ML_CODEMIXED, {"voice": female_voice}),
        ("06_ml_short.wav", "ml", ML_SHORT, {"voice": female_voice}),
    ]

    # Add 07_ml_clone if saved OmniVoice profile reference exists
    ref_wav = REF_DIR / "ref.wav"
    ref_txt = REF_DIR / "ref.txt"
    ref_meta = REF_DIR / "meta.json"
    if ref_wav.is_file() and ref_txt.is_file():
        ref_text_val = ref_txt.read_text(encoding="utf-8").strip()
        ref_lang_val = "en"
        if ref_meta.is_file():
            try:
                ref_lang_val = json.loads(ref_meta.read_text(encoding="utf-8")).get("language", "en") or "en"
            except Exception:
                pass
        clips.append(
            (
                "07_ml_clone.wav",
                "ml",
                ML_GREETING_QUESTION,
                {
                    "ref_audio": str(ref_wav),
                    "ref_text": ref_text_val,
                    "ref_lang": ref_lang_val,
                },
            )
        )
    else:
        print(f"[SKIP] 07_ml_clone.wav: reference not found at {REF_DIR}")

    print("\n=== Single-Stream Benchmarks (streaming) ===")
    written_files: List[Path] = []
    for fname, lang, text, vkwargs in clips:
        chunks, ttfa_ms, total_ms, audio_s, rtf = stream_one(tts, text, lang=lang, **vkwargs)
        out_path = out_dir / fname
        save_pcm16_wav(out_path, chunks)
        written_files.append(out_path)
        print(
            f"[OK] {fname:20s} | lang={lang} | "
            f"ttfa={ttfa_ms:7.1f} ms | total={total_ms:7.1f} ms | "
            f"audio={audio_s:5.2f} s | rtf={rtf:.3f}"
        )

    # 5-way concurrency probe
    print("\n=== 5-Way Concurrent Streaming Probe (Malayalam) ===")
    barrier = threading.Barrier(5)

    def _worker(idx: int):
        barrier.wait()
        _, ttfa_ms, total_ms, audio_s, rtf = stream_one(
            tts, ML_GREETING_QUESTION, lang="ml", voice=female_voice
        )
        return idx, ttfa_ms, total_ms, audio_s, rtf

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_worker, range(5)))

    ttfas = [r[1] for r in results]
    for idx, ttfa_ms, total_ms, audio_s, rtf in results:
        print(
            f"  stream {idx}: ttfa={ttfa_ms:7.1f} ms | total={total_ms:7.1f} ms | "
            f"audio={audio_s:5.2f} s | rtf={rtf:.3f}"
        )
    p50_ttfa = statistics.median(ttfas)
    max_ttfa = max(ttfas)
    print(f"5-way concurrent TTFA: p50={p50_ttfa:.1f} ms | max={max_ttfa:.1f} ms")
    print(f"GPU memory after bench: {gpu_memory_str()}")

    # Copy WAVs to frontend/dist/_spike/ for Mac playback
    spike_dist = REPO_ROOT / "frontend" / "dist" / "_spike"
    spike_dist.mkdir(parents=True, exist_ok=True)
    names: List[str] = []
    for p in written_files:
        shutil.copy2(p, spike_dist / p.name)
        names.append(p.name)
    (spike_dist / "index.txt").write_text("\n".join(names) + "\n", encoding="utf-8")

    print("\n" + "=" * 78)
    print(f"Copied {len(names)} WAV files to {spike_dist}/ with index.txt")
    print("!!! LOUD REMINDER: Run `rm -r frontend/dist/_spike` after listening !!!")
    print("!!! frontend/dist/ is publicly served by the gateway.              !!!")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
