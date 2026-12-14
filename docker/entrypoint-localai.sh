#!/usr/bin/env bash
set -euo pipefail

# Resolve LLAMACPP_PARALLEL=0 ("auto") from free GPU VRAM using the same
# formula as app/core/capacity.py and scripts/lib/services.sh:
#   max(4, (free_vram_mb - 2048) // 80)
# Falls back to 24 on CPU/non-NVIDIA hosts.
parallel_slots="${LLAMACPP_PARALLEL:-0}"
if [ "${parallel_slots}" = "0" ] || [ -z "${parallel_slots}" ]; then
    free_mb=""
    if command -v nvidia-smi >/dev/null 2>&1; then
        free_mb="$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n1 | tr -d '[:space:]' || true)"
    fi
    if [ -n "${free_mb}" ] && [ "${free_mb}" -eq "${free_mb}" ] 2>/dev/null; then
        avail=$((free_mb - 2048))
        if [ "${avail}" -lt 0 ]; then
            avail=0
        fi
        parallel_slots=$((avail / 80))
        if [ "${parallel_slots}" -lt 4 ]; then
            parallel_slots=4
        fi
        echo "[localai-entrypoint] LLAMACPP_PARALLEL=${parallel_slots} (auto-calculated from ${free_mb} MB free VRAM)"
    else
        parallel_slots=24
        echo "[localai-entrypoint] LLAMACPP_PARALLEL=${parallel_slots} (auto-calculated CPU/non-NVIDIA fallback)"
    fi
fi

export PARALLEL_REQUESTS=true
export LLAMACPP_PARALLEL="${parallel_slots}"

if [ -x /entrypoint.sh ]; then
    exec /entrypoint.sh "$@"
fi
exec local-ai "$@"
