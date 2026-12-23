"""Server-side voice bank helpers for OmniVoice speaker profiles."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Dict, List
import wave

import numpy as np

VOICES_ROOT = Path("models/tts/voices")
REPO_VOICE_BANK_ROOT = Path("voice_bank")
AUDITION_DIR_NAME = "_audition"
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
TARGET_SAMPLE_RATE = 24000


def validate_profile_id(profile_id: str) -> str:
    """Validate profile_id (lowercase letters, digits, '-', '_' only; no path traversal)."""
    pid = (profile_id or "").strip()
    if not PROFILE_ID_RE.match(pid):
        raise ValueError(
            f"Invalid profile_id {profile_id!r}: must match ^[a-z0-9][a-z0-9_-]*$ "
            "(lowercase letters, digits, '-' and '_' only)."
        )
    return pid


def get_profile_dir(profile_id: str, voices_root: Path = VOICES_ROOT) -> Path:
    pid = validate_profile_id(profile_id)
    root_resolved = voices_root.resolve()
    target = (voices_root / pid).resolve()
    if target.parent != root_resolved:
        raise ValueError(f"Invalid profile path for {profile_id!r}")
    return voices_root / pid


def resolve_profile_dir(
    profile_id: str,
    voices_root: Path = VOICES_ROOT,
    repo_root: Path = REPO_VOICE_BANK_ROOT,
) -> Path:
    """Resolve a profile directory, preferring local models/tts/voices/ over repo voice_bank/."""
    pid = validate_profile_id(profile_id)
    for base in (voices_root, repo_root):
        candidate = base / pid
        if (candidate / "ref.wav").is_file() and (candidate / "ref.txt").is_file():
            return candidate
    raise FileNotFoundError(f"Profile '{pid}' not found in {voices_root} or {repo_root}")


def list_bank_profiles(
    voices_root: Path = VOICES_ROOT,
    repo_root: Path = REPO_VOICE_BANK_ROOT,
) -> List[Dict[str, Any]]:
    """Discover all valid voice profiles under voice_bank/ and models/tts/voices/."""
    by_pid: Dict[str, Dict[str, Any]] = {}
    for base in (repo_root, voices_root):
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if not entry.is_dir():
                continue
            pid = entry.name
            if pid.startswith("_") or pid.startswith("."):
                continue
            if not PROFILE_ID_RE.match(pid):
                continue
            ref_wav = entry / "ref.wav"
            ref_txt = entry / "ref.txt"
            if not ref_wav.is_file() or not ref_txt.is_file():
                continue
            meta: Dict[str, Any] = {}
            meta_path = entry / "meta.json"
            if meta_path.is_file():
                try:
                    loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except Exception:
                    pass
            vid = f"profile:{pid}"
            by_pid[pid] = {
                "voice_id": vid,
                "id": vid,
                "profile_id": pid,
                "name": str(meta.get("name") or pid),
                "category": "profile",
                "gender": str(meta.get("gender") or "unknown"),
                "language": str(meta.get("language") or "multilingual"),
                "instruct": str(meta.get("instruct") or ""),
                "source": str(meta.get("source") or "designed"),
                "created_at": str(meta.get("created_at") or ""),
                "ref_dir": str(entry),
            }
    return [by_pid[k] for k in sorted(by_pid.keys())]


def resample_wav_to_24k_mono(src_wav: Path, dst_wav: Path) -> float:
    """Convert any PCM WAV to 24 kHz 16-bit mono WAV and return duration in seconds."""
    with wave.open(str(src_wav), "rb") as wf:
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sampwidth == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1)

    duration_s = float(len(samples)) / float(framerate) if framerate > 0 else 0.0
    if framerate != TARGET_SAMPLE_RATE and len(samples) > 0:
        new_len = max(1, int(round(len(samples) * TARGET_SAMPLE_RATE / framerate)))
        x_old = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)

    pcm_int16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
    dst_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst_wav), "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(TARGET_SAMPLE_RATE)
        out_wf.writeframes(pcm_int16.tobytes())
    return duration_s
