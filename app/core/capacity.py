"""Hardware VRAM detection and dynamic concurrency capacity resolution."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("voice_agent.capacity")

KV_CACHE_PER_SLOT_MB = 80
RESERVED_VRAM_MB = 2048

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
    """Resolve concurrency capacity from env overrides (0 = uncapped/auto) and detected hardware.

    All software caps default to uncapped (None / sys.maxsize) on both NVIDIA GPU and Mac MPS/CPU.
    LOCALAI_PARALLEL_SLOTS=0 auto-calculates llama.cpp --parallel slots from free VRAM.
    """
    if vram_info is None:
        vram_info = query_gpu_vram()

    is_gpu = vram_info is not None

    # 1. LLM parallel slots (startup flag for LocalAI llama.cpp)
    parallel_override = _env_int("LOCALAI_PARALLEL_SLOTS", 0)
    if parallel_override > 0:
        parallel_slots = parallel_override
        parallel_slots_source = f"env override ({parallel_override})"
    elif is_gpu:
        free_mb = int(vram_info["free_mb"])
        available_for_slots = max(0, free_mb - RESERVED_VRAM_MB)
        parallel_slots = max(4, available_for_slots // KV_CACHE_PER_SLOT_MB)
        parallel_slots_source = f"auto ({free_mb} MB free / {KV_CACHE_PER_SLOT_MB} MB per slot)"
    else:
        # Mac MPS / CPU fallback (~4GB available for KV cache estimate -> 24 slots)
        parallel_slots = max(4, (4096 - RESERVED_VRAM_MB) // KV_CACHE_PER_SLOT_MB)
        parallel_slots_source = f"auto (MPS/CPU fallback: {parallel_slots} slots)"

    # 2. TTS gate (0 = uncapped)
    tts_override = _env_int("TTS_GATE_SIZE", 0)
    tts_gate_size: Optional[int] = tts_override if tts_override > 0 else None

    # 3. STT bridge streams (0 = uncapped -> sys.maxsize)
    bridge_override = _env_int("STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS", 0) or _env_int(
        "BRIDGE_ADMITTED_STREAMS", 0
    )
    bridge_admitted_streams = bridge_override if bridge_override > 0 else sys.maxsize

    bridge_max_override = _env_int("STREAMING_BRIDGE_MAX_STREAMS", 0) or _env_int(
        "BRIDGE_MAX_STREAMS", 0
    )
    bridge_max_streams = bridge_max_override if bridge_max_override > 0 else sys.maxsize

    # 4. Backend limiter (0 = uncapped -> None)
    backend_override = _env_int("BACKEND_CAP", 0)
    backend_cap: Optional[int] = backend_override if backend_override > 0 else None

    if is_gpu:
        estimated_interviews = max(4, int(vram_info["free_mb"]) // 200)
    else:
        estimated_interviews = 4

    return {
        "is_gpu": is_gpu,
        "vram": vram_info,
        "parallel_slots": parallel_slots,
        "parallel_slots_source": parallel_slots_source,
        "tts_gate_size": tts_gate_size,
        "bridge_admitted_streams": bridge_admitted_streams,
        "bridge_max_streams": bridge_max_streams,
        "backend_cap": backend_cap,
        "estimated_interviews": estimated_interviews,
    }
