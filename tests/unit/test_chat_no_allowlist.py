"""Unit tests verifying /v1/chat/completions does not enforce static LLM allow-list."""

import pytest
from unittest.mock import AsyncMock
from httpx import ASGITransport, AsyncClient

from app.api import chat as chat_api
from app.core.config import settings
from app.main import app
from app.schemas.chat import ChatCompletionResponse, ChatMessage
from app.services.model_registry import model_registry

AUTH_HEADER = {"xi-api-key": settings.ADMIN_API_KEY}


@pytest.mark.asyncio
async def test_chat_completions_allows_any_installed_llm_despite_static_allowlist(monkeypatch):
    monkeypatch.setattr(
        settings,
        "LOCALAI_ALLOWED_LLM_MODELS",
        "llama-3.2-1b-instruct,llama-3.2-3b-instruct",
    )
    monkeypatch.setattr(
        model_registry,
        "list_models",
        AsyncMock(
            return_value=[
                {"id": "parable-granite-4.1-3b-claude-fable-5", "task": "llm"},
                {"id": "llama-3.2-1b-instruct", "task": "llm"},
            ]
        ),
    )

    async def fake_complete(req):
        return ChatCompletionResponse(
            id="chatcmpl-test",
            created=1700000000,
            model=req.model,
            choices=[
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        )

    monkeypatch.setattr(chat_api.llm_client, "complete", fake_complete)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for model_id in ("parable-granite-4.1-3b-claude-fable-5", "llama-3.2-1b-instruct"):
            resp = await client.post(
                "/v1/chat/completions",
                headers=AUTH_HEADER,
                json={
                    "model": model_id,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False,
                },
            )
            assert resp.status_code == 200
            assert resp.json()["model"] == model_id
