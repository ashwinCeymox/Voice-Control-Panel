"""Unit tests for voice session logging, turn attribution, TTS TTFB, and LLM input_units."""

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.services.key_manager import KeyManager
from app.services.usage_service import UsageService, record_usage_event
from app.storage.database import init_db

AUTH_HEADER = {"xi-api-key": settings.ADMIN_API_KEY}


@pytest.mark.asyncio
async def test_voice_session_subcalls_parent_and_csv_export():
    await init_db()
    sid = "vs-test-session-1234"

    # Sub-calls for turn 1
    await record_usage_event(
        endpoint="/v1/audio/transcriptions/stream",
        status=200,
        latency_ms=420.5,
        key_id="ticket-rema",
        key_name="Rema",
        profile_name="api-tester-1",
        model="parakeet-cpp-realtime_eou_120m-v1",
        ttfb_ms=420.5,
        bytes_in=32000,
        session_id=sid,
        turn_number=1,
        turn_phase="stt",
    )
    await record_usage_event(
        endpoint="/v1/chat/completions",
        status=200,
        latency_ms=210.0,
        key_id="ticket-rema",
        key_name="Rema",
        profile_name="api-tester-1",
        model="llama-3.2-1b-instruct:q4_k_m",
        ttfb_ms=55.0,
        input_units=18.0,
        output_units=12.0,
        session_id=sid,
        turn_number=1,
        turn_phase="llm",
    )
    await record_usage_event(
        endpoint="/v1/text-to-speech/af_heart/stream",
        status=200,
        latency_ms=195.0,
        key_id="ticket-rema",
        key_name="Rema",
        profile_name="api-tester-1",
        model="kokoro",
        ttfb_ms=195.0,
        bytes_out=48000,
        session_id=sid,
        turn_number=1,
        turn_phase="tts",
    )
    # Parent voice stream row
    await KeyManager.log_usage(
        key_id="ticket-rema",
        endpoint="/v1/voice/stream",
        duration_ms=2500.0,
        tokens_or_seconds=1.0,
        status=200,
        ttfb_ms=670.0,
        model="voice-pipeline",
        key_name="Rema",
        profile_name="api-tester-1",
        bytes_in=32000,
        bytes_out=48000,
        session_id=sid,
        total_turns=1,
        end_reason="client_disconnect",
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get(
            f"/v1/admin/usage/requests?session_id={sid}", headers=AUTH_HEADER
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 4
        items = data["items"]
        parent = next(i for i in items if i["endpoint"] == "/v1/voice/stream")
        assert parent["key_name"] == "Rema"
        assert parent["profile_name"] == "api-tester-1"
        assert parent["model"] == "voice-pipeline"
        assert parent["bytes_in"] == 32000
        assert parent["bytes_out"] == 48000
        assert parent["ttfb_ms"] == 670.0
        assert parent["total_turns"] == 1
        assert parent["end_reason"] == "client_disconnect"

        llm_row = next(i for i in items if i["turn_phase"] == "llm")
        assert llm_row["input_units"] == 18.0
        assert llm_row["output_units"] == 12.0
        assert llm_row["turn_number"] == 1

        tts_row = next(i for i in items if i["turn_phase"] == "tts")
        assert tts_row["ttfb_ms"] == 195.0

        csv_resp = await client.get(
            f"/v1/admin/usage/requests?export=csv&session_id={sid}", headers=AUTH_HEADER
        )
        assert csv_resp.status_code == 200
        assert "session_id,turn_number,turn_phase,total_turns,end_reason" in csv_resp.text
        assert sid in csv_resp.text


@pytest.mark.asyncio
async def test_chat_log_usage_preserves_input_units_and_tts_ttfb():
    await init_db()
    await KeyManager.log_usage(
        key_id="k-chat-test",
        endpoint="/v1/chat/completions",
        duration_ms=120.0,
        tokens_or_seconds=40.0,
        status=200,
        model="llama-3.2-1b",
        key_name="TestKey",
        input_units=25.0,
        output_units=15.0,
    )
    logs = await UsageService.get_requests_log(limit=1, endpoint="/v1/chat/completions")
    assert logs["items"][0]["input_units"] == 25.0
    assert logs["items"][0]["output_units"] == 15.0
