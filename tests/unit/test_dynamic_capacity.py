"""Unit tests for VRAM-based dynamic capacity, uncapped limiters, TTS queuing, and /health/capacity."""

import asyncio
import sys
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.capacity import resolve_runtime_capacity
from app.core.config import settings
from app.core.limits import BackendLimiter
from app.main import app
from app.providers.localtts_client import TTSGate

AUTH_HEADER = {"xi-api-key": settings.ADMIN_API_KEY}


def test_resolve_runtime_capacity_gpu_vs_mps(monkeypatch):
    for var in (
        "TTS_GATE_SIZE",
        "BRIDGE_ADMITTED_STREAMS",
        "STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS",
        "BRIDGE_MAX_STREAMS",
        "STREAMING_BRIDGE_MAX_STREAMS",
        "BACKEND_CAP",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. NVIDIA GPU with 24,000 MB free VRAM
    gpu_cap = resolve_runtime_capacity(
        {"gpu_name": "NVIDIA A100", "used_mb": 8768, "free_mb": 24000, "total_mb": 32768, "utilization_pct": 10}
    )
    assert gpu_cap["is_gpu"] is True
    assert gpu_cap["tts_gate_size"] == 120
    assert gpu_cap["bridge_admitted_streams"] == sys.maxsize
    assert gpu_cap["backend_cap"] is None

    # 2. Env overrides respected
    monkeypatch.setenv("TTS_GATE_SIZE", "8")
    monkeypatch.setenv("BACKEND_CAP", "15")
    override_cap = resolve_runtime_capacity(
        {"gpu_name": "NVIDIA A100", "used_mb": 8768, "free_mb": 24000, "total_mb": 32768, "utilization_pct": 10}
    )
    assert override_cap["tts_gate_size"] == 8
    assert override_cap["backend_cap"] == 15

    # 3. Mac MPS fallback (nvidia-smi absent)
    monkeypatch.delenv("TTS_GATE_SIZE", raising=False)
    monkeypatch.delenv("BACKEND_CAP", raising=False)
    import app.core.capacity as cap_mod
    monkeypatch.setattr(cap_mod, "query_gpu_vram", lambda use_cache=True: None)
    mps_cap = resolve_runtime_capacity(None)
    assert mps_cap["is_gpu"] is False
    assert mps_cap["tts_gate_size"] == 2
    assert mps_cap["bridge_admitted_streams"] == 5
    assert mps_cap["backend_cap"] == 10


@pytest.mark.asyncio
async def test_uncapped_limiter_and_tts_gate_queuing():
    limiter = BackendLimiter(backend_cap=None, per_key_cap=None, queue_timeout=5.0)
    max_seen = 0

    async def worker(i: int):
        nonlocal max_seen
        async with limiter.acquire(key_id="same-key", backend="stt") as lease:
            if lease.active_concurrency > max_seen:
                max_seen = lease.active_concurrency
            await asyncio.sleep(0.02)

    await asyncio.gather(*(worker(i) for i in range(12)))
    assert max_seen == 12
    assert limiter.stats()["active_requests"] == 0

    gate = TTSGate(total_slots=1, queue_timeout_s=5.0)
    completed = []

    async def tts_job(i: int):
        async with gate.acquire():
            await asyncio.sleep(0.01)
            completed.append(i)

    await asyncio.gather(*(tts_job(i) for i in range(3)))
    assert len(completed) == 3
    assert gate.stats() == {"total_slots": 1, "in_use": 0, "queued": 0}


@pytest.mark.asyncio
async def test_health_capacity_endpoint():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unauth = await client.get("/health/capacity")
        assert unauth.status_code == 401

        resp = await client.get("/health/capacity", headers=AUTH_HEADER)
        assert resp.status_code == 200
        body = resp.json()
        assert "tts_gate" in body
        assert "stt_bridge" in body
        assert "backend_limiter" in body
        assert "vram" in body
        assert "estimated_capacity" in body
