"""Hardware VRAM detection and dynamic concurrency capacity resolution."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("voice_agent.capacity")

_VRAM_CACHE: Optional[Dict[str, Any]] = None
_VRAM_CACHE_TS: float = 0.0
_VRAM_CACHE_TTL_S: float = 5.0


def query_gpu_vram(use_cache: bool = True) -> Optional[Dict[str, Any]]:
    """Query NVIDIA GPU VRAM via nvidia-smi. Returns None on Mac/CPU or if unavailable."""
    global _VRAM_CACHE, _VRAM_CACHE_TS
    now = time.monotonic()
    if use_cache and _VRAM_CACHE is not None and (now - _VRAM_CACHE_TS) < _VRAM_CACHE_TTL_S:
        return dict(_VRAM_CACHE)

    try:
        res = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.free,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            first_gpu = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_gpu.split(",")]
            if len(parts) >= 5:
                info = {
                    "gpu_name": parts[0],
                    "used_mb": int(float(parts[1])),
                    "free_mb": int(float(parts[2])),
                    "total_mb": int(float(parts[3])),
                    "utilization_pct": int(float(parts[4])),
                }
                _VRAM_CACHE = info
                _VRAM_CACHE_TS = now
                return dict(info)
    except FileNotFoundError:
        return None
    except Exception as exc:
        logger.debug("nvidia-smi query skipped: %s", exc)
    return None


def _env_int(name: str, default: int = 0) -> int:
    try:
        return int(os.environ.get(name, str(default)) or str(default))
    except ValueError:
        return default


def resolve_runtime_capacity(
    vram_info: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Resolve concurrency capacity from env overrides (0 = auto) and detected hardware.

    - NVIDIA GPU (nvidia-smi present):
      - TTS gate: max(1, free_mb // 200) (~200MB per concurrent Kokoro synthesis)
      - STT bridge streams: uncapped (sys.maxsize)
      - Backend limiter: uncapped (None)
    - Mac MPS / CPU (nvidia-smi absent):
      - TTS gate: 2
      - STT bridge streams: 5
      - Backend cap: 10
    """
    if vram_info is None:
        vram_info = query_gpu_vram()

    is_gpu = vram_info is not None

    tts_override = _env_int("TTS_GATE_SIZE", 0)
    if tts_override > 0:
        tts_gate_size = tts_override
    elif is_gpu:
        tts_gate_size = max(1, int(vram_info["free_mb"]) // 200)
    else:
        tts_gate_size = 2

    bridge_override = _env_int("STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS", 0) or _env_int(
        "BRIDGE_ADMITTED_STREAMS", 0
    )
    if bridge_override > 0:
        bridge_admitted_streams = bridge_override
    elif is_gpu:
        bridge_admitted_streams = sys.maxsize
    else:
        bridge_admitted_streams = 5

    bridge_max_override = _env_int("STREAMING_BRIDGE_MAX_STREAMS", 0) or _env_int(
        "BRIDGE_MAX_STREAMS", 0
    )
    if bridge_max_override > 0:
        bridge_max_streams = bridge_max_override
    elif is_gpu:
        bridge_max_streams = sys.maxsize
    else:
        bridge_max_streams = 5

    backend_override = _env_int("BACKEND_CAP", 0)
    if backend_override > 0:
        backend_cap: Optional[int] = backend_override
    elif is_gpu:
        backend_cap = None  # uncapped
    else:
        backend_cap = 10

    if is_gpu:
        # Informational rough estimate (~1.7GB shared + ~200MB per concurrent TTS, CPU/LLM bound)
        estimated_interviews = max(2, min(tts_gate_size, max(10, int(vram_info["free_mb"]) // 500)))
    else:
        estimated_interviews = 2

    return {
        "is_gpu": is_gpu,
        "vram": vram_info,
        "tts_gate_size": tts_gate_size,
        "bridge_admitted_streams": bridge_admitted_streams,
        "bridge_max_streams": bridge_max_streams,
        "backend_cap": backend_cap,
        "estimated_interviews": estimated_interviews,
    }
