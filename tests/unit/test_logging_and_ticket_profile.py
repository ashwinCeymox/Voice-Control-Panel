"""Unit tests for IST request logging, telemetry fields, and WS ticket profile attribution."""

import logging
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.limits import BackendLimiter
from app.core.logging import RedactingFormatter, format_iso_timestamp, log_request_telemetry
from app.core.security import (
    ApiKeyRecord,
    create_websocket_ticket,
    validate_and_consume_ticket_record,
)
from app.main import app
from app.services.key_manager import KeyManager
from app.services.usage_service import UsageService, record_usage_event
from app.storage.database import get_db, init_db


def test_ist_timestamp_formatting_and_telemetry_fields():
    ts_str = format_iso_timestamp(1700000000.0)
    assert ts_str.endswith("+05:30")

    formatter = RedactingFormatter(fmt="%(asctime)s %(message)s")
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    formatted = formatter.format(rec)
    assert "+05:30" in formatted

    payload = log_request_telemetry(
        stage="STT",
        engine="parakeet.cpp",
        model="parakeet-cpp-realtime_eou_120m-v1",
        endpoint="/v1/audio/transcriptions/stream",
        streaming=True,
        http_status=200,
        finish_reason="stop",
        queue_wait_ms=1.2,
        ttfb_ms=42.0,
        latency_ms=120.0,
        rtf=0.12,
        audio_input_ms=1000.0,
        sample_rate_hz=16000,
        output_characters=18,
        active_concurrency=1,
    )
    assert payload["timestamp"].endswith("+05:30")
    assert payload["stage"] == "STT"
    assert payload["gpu_memory_used_mb"] is None
    assert payload["gpu_memory_free_mb"] is None
    assert payload["gpu_utilization_pct"] is None


def test_websocket_ticket_preserves_key_record():
    rec = ApiKeyRecord(
        id="key-ashwin-1",
        name="Ashwin's Key",
        role="caller",
        scopes=["stt", "stt_stream"],
        created_at=0.0,
        profile_id="prof-ashwin",
    )
    ticket = create_websocket_ticket("Ashwin's Key", key_record=rec)
    user, restored = validate_and_consume_ticket_record(ticket)
    assert user == "Ashwin's Key"
    assert restored is not None
    assert restored.id == "key-ashwin-1"
    assert restored.name == "Ashwin's Key"
    assert restored.profile_id == "prof-ashwin"


@pytest.mark.asyncio
async def test_backend_limiter_yields_lease_and_usage_preserves_key_and_ist():
    await init_db()
    limiter = BackendLimiter(backend_cap=2, per_key_cap=2, queue_timeout=1.0)
    async with limiter.acquire(key_id="k1", backend="stt") as lease:
        assert lease.queue_wait_ms >= 0.0
        assert lease.active_concurrency == 1

    await record_usage_event(
        endpoint="/v1/audio/transcriptions/stream",
        status=200,
        latency_ms=150.0,
        key_id="ticket-nonexistent-id",
        profile_id="prof-test",
        key_name="Ashwin's Key",
        profile_name="Ashwin Profile",
        model="parakeet-cpp-realtime_eou_120m-v1",
        stage="STT",
        engine="parakeet.cpp",
        streaming=True,
        finish_reason="stop",
        queue_wait_ms=lease.queue_wait_ms,
        active_concurrency=lease.active_concurrency,
        rtf=0.15,
        audio_input_ms=1000.0,
        sample_rate_hz=16000,
        output_characters=12,
    )

    data = await UsageService.get_requests_log(
        limit=5, endpoint="/v1/audio/transcriptions/stream"
    )
    assert data["items"]
    latest = data["items"][0]
    assert latest["key_name"] == "Ashwin's Key"
    assert latest["profile_name"] == "Ashwin Profile"
    assert latest["timestamp_iso"].endswith("+05:30")


@pytest.mark.asyncio
async def test_auth_ticket_endpoint_binds_key_record():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/v1/auth/ticket",
            headers={"Authorization": f"Bearer {settings.ADMIN_API_KEY}"},
        )
        assert resp.status_code == 200
        ticket = resp.json()["ticket"]
        user, restored = validate_and_consume_ticket_record(ticket)
        assert user is not None
        assert restored is not None
        assert restored.role == "admin"
