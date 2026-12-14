"""Unit tests for uncapped concurrency, VRAM-based LLM parallel slots, TTS queuing, and /health/capacity."""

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


def test_resolve_runtime_capacity_gpu_and_mps_uncapped(monkeypatch):
    for var in (
        "LOCALAI_PARALLEL_SLOTS",
        "TTS_GATE_SIZE",
        "BRIDGE_ADMITTED_STREAMS",
        "STREAMING_BRIDGE_DEFAULT_ADMITTED_STREAMS",
        "BRIDGE_MAX_STREAMS",
        "STREAMING_BRIDGE_MAX_STREAMS",
        "BACKEND_CAP",
    ):
        monkeypatch.delenv(var, raising=False)

    # 1. NVIDIA GPU with 24,000 MB free VRAM -> 274 parallel slots, all gates uncapped
    gpu_cap = resolve_runtime_capacity(
        {"gpu_name": "NVIDIA A100", "used_mb": 8768, "free_mb": 24000, "total_mb": 32768, "utilization_pct": 10}
    )
    assert gpu_cap["is_gpu"] is True
    assert gpu_cap["parallel_slots"] == 274
    assert "24000 MB free / 80 MB per slot" in gpu_cap["parallel_slots_source"]
    assert gpu_cap["tts_gate_size"] is None
    assert gpu_cap["bridge_admitted_streams"] == sys.maxsize
    assert gpu_cap["backend_cap"] is None

    # 2. Env overrides respected
    monkeypatch.setenv("LOCALAI_PARALLEL_SLOTS", "20")
    monkeypatch.setenv("TTS_GATE_SIZE", "8")
    monkeypatch.setenv("BACKEND_CAP", "15")
    override_cap = resolve_runtime_capacity(
        {"gpu_name": "NVIDIA A100", "used_mb": 8768, "free_mb": 24000, "total_mb": 32768, "utilization_pct": 10}
    )
    assert override_cap["parallel_slots"] == 20
    assert override_cap["tts_gate_size"] == 8
    assert override_cap["backend_cap"] == 15

    # 3. Mac MPS fallback (nvidia-smi absent) -> still uncapped, 25 parallel slots
    for var in ("LOCALAI_PARALLEL_SLOTS", "TTS_GATE_SIZE", "BACKEND_CAP"):
        monkeypatch.delenv(var, raising=False)
    import app.core.capacity as cap_mod
    monkeypatch.setattr(cap_mod, "query_gpu_vram", lambda use_cache=True: None)
    mps_cap = resolve_runtime_capacity(None)
    assert mps_cap["is_gpu"] is False
    assert mps_cap["parallel_slots"] == 25
    assert mps_cap["tts_gate_size"] is None
    assert mps_cap["bridge_admitted_streams"] == sys.maxsize
    assert mps_cap["backend_cap"] is None


@pytest.mark.asyncio
async def test_uncapped_limiter_and_tts_gate_uncapped_vs_queued():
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

    # Uncapped TTSGate
    uncapped_gate = TTSGate(total_slots=None)
    assert uncapped_gate.stats() == {"cap": "uncapped", "active": 0, "queued": 0}
    async with uncapped_gate.acquire():
        assert uncapped_gate.stats()["active"] == 1
    assert uncapped_gate.stats()["active"] == 0

    # Overridden TTSGate queues gracefully without rejecting
    queued_gate = TTSGate(total_slots=1, queue_timeout_s=5.0)
    completed = []

    async def tts_job(i: int):
        async with queued_gate.acquire():
            await asyncio.sleep(0.01)
            completed.append(i)

    await asyncio.gather(*(tts_job(i) for i in range(3)))
    assert len(completed) == 3
    assert queued_gate.stats() == {"cap": 1, "active": 0, "queued": 0}


@pytest.mark.asyncio
async def test_health_capacity_endpoint():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unauth = await client.get("/health/capacity")
        assert unauth.status_code == 401

        resp = await client.get("/health/capacity", headers=AUTH_HEADER)
        assert resp.status_code == 200
        body = resp.json()
        assert "llm" in body
        assert "parallel_slots" in body["llm"]
        assert "parallel_slots_source" in body["llm"]
        assert body["tts_gate"]["cap"] in ("uncapped",) or isinstance(body["tts_gate"]["cap"], int)
        assert body["stt_bridge"]["cap"] == "uncapped" or isinstance(body["stt_bridge"]["cap"], int)
        assert body["backend_limiter"]["cap"] == "uncapped" or isinstance(body["backend_limiter"]["cap"], int)
        assert "vram" in body
        assert "estimated_capacity" in body
