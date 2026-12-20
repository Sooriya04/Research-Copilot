"""
tests/test_chat_errors.py
File use: Tests real, structured chat error classification and honest error surfacing across /api/v1/chat/message and /api/v1/chat/stream.
- test_classify_provider_exception_mapping: Verifies HTTP 401/403, 429, Timeout, ConnectError, generic errors, secret redaction, and 200-char truncation.
- test_chat_stream_emits_error_and_done_without_leaking_exceptions: Verifies /chat/stream emits error -> done for 401, 429, timeout, and ConnectError.
- test_chat_stream_midstream_failure_saves_partial_and_emits_partial_done: Verifies mid-stream failure persists partial text (is_partial=True) and emits error + done(partial).
- test_chat_stream_missing_api_key_preflight_error: Verifies unconfigured cloud provider emits bad_key before streaming.
- test_chat_message_returns_http_errors_and_no_canned_fallback: Verifies /chat/message HTTP statuses, error JSON, no assistant persistence on error, and absence of canned fallback in src/.
- test_chat_message_no_relevant_information_paper_mode_skips_llm: Verifies paper mode guard returns no_relevant_information without invoking the LLM.
"""

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.chat.errors import ChatErrorCode, classify_provider_exception
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, ChatMessageModel
from src.providers.base import BaseLLMProvider, ProviderAuthenticationError, ProviderUnavailableException, RateLimitError


def _parse_sse(body: str):
    events = []
    for block in re.split(r"\r?\n\r?\n", body.strip()):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_errors_test.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"timeout": 30.0},
    )
    event.listen(test_engine.sync_engine, "connect", set_sqlite_pragma)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


def test_classify_provider_exception_mapping():
    req = httpx.Request("POST", "https://api.example.com/v1/chat")
    e401 = httpx.HTTPStatusError("401", request=req, response=httpx.Response(401, request=req))
    e403 = httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))
    e429 = httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))

    c401 = classify_provider_exception(e401, "openai")
    assert c401.code == ChatErrorCode.bad_key
    assert c401.retryable is False
    assert c401.http_status == 401

    assert classify_provider_exception(e403, "gemini").code == ChatErrorCode.bad_key
    assert classify_provider_exception(ProviderAuthenticationError("bad"), "groq").code == ChatErrorCode.bad_key

    c429 = classify_provider_exception(e429, "openrouter")
    assert c429.code == ChatErrorCode.rate_limited
    assert c429.retryable is True
    assert c429.http_status == 429
    assert classify_provider_exception(RateLimitError("slow down"), "groq").code == ChatErrorCode.rate_limited

    c_to = classify_provider_exception(httpx.ReadTimeout("timed out"), "deepseek")
    assert c_to.code == ChatErrorCode.timeout
    assert c_to.retryable is True
    assert c_to.http_status == 504
    assert classify_provider_exception(asyncio.TimeoutError(), "agy").code == ChatErrorCode.timeout

    c_conn = classify_provider_exception(httpx.ConnectError("Connection refused"), "ollama")
    assert c_conn.code == ChatErrorCode.provider_unavailable
    assert c_conn.retryable is True
    assert c_conn.http_status == 503
    assert classify_provider_exception(ProviderUnavailableException("agy down"), "agy").code == ChatErrorCode.provider_unavailable

    long_msg = "sk-secretkey123456789 " + ("x" * 300)
    c_gen = classify_provider_exception(RuntimeError(long_msg), "nvidia")
    assert c_gen.code == ChatErrorCode.provider_error
    assert c_gen.retryable is True
    assert c_gen.http_status == 502
    assert "sk-secretkey123456789" not in c_gen.message
    assert len(c_gen.message) <= 220


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_code", "expected_retryable"),
    [
        (lambda: ProviderAuthenticationError("HTTP 401"), "bad_key", False),
        (lambda: RateLimitError("HTTP 429"), "rate_limited", True),
        (lambda: httpx.ReadTimeout("timeout"), "timeout", True),
        (lambda: httpx.ConnectError("Connection refused"), "provider_unavailable", True),
    ],
)
async def test_chat_stream_emits_error_and_done_without_leaking_exceptions(
    client_and_db, monkeypatch, exc_factory, expected_code, expected_retryable
):
    client, _ = client_and_db

    class FailingStreamProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            raise exc_factory()
            yield ""  # pragma: no cover

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openai", "model": "gpt-4o", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FailingStreamProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"provider": "openai", "model": "gpt-4o", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [ev[0] for ev in events] == ["error", "done"]
    err_payload = events[0][1]
    assert err_payload["code"] == expected_code
    assert err_payload["provider"] == "openai"
    assert err_payload["retryable"] is expected_retryable
    assert isinstance(err_payload["message"], str) and err_payload["message"]
    assert events[1][1] == {"status": "error"}


@pytest.mark.asyncio
async def test_chat_stream_midstream_failure_saves_partial_and_emits_partial_done(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class MidstreamFailProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Partial "
            yield "answer"
            raise httpx.ReadTimeout("stream stalled")

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "groq", "model": "qwen", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: MidstreamFailProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "provider": "groq", "messages": [{"role": "user", "content": "Explain"}]},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [ev[0] for ev in events] == ["delta", "delta", "error", "done"]
    assert events[2][1]["code"] == "timeout"
    assert events[3][1] == {"status": "partial"}

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["content"] == "Partial answer"
    assert msgs[1]["is_partial"] is True


@pytest.mark.asyncio
async def test_chat_stream_missing_api_key_preflight_error(client_and_db, monkeypatch):
    client, _ = client_and_db

    class RealLikeProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            return ""

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            yield "should not run"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openai", "model": "gpt-4o", "has_key": False, "api_key": ""}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: RealLikeProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"provider": "openai", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert [ev[0] for ev in events] == ["error", "done"]
    assert events[0][1]["code"] == "bad_key"
    assert "No API key configured for openai" in events[0][1]["message"]
    assert events[1][1] == {"status": "error"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status", "expected_code"),
    [
        (lambda: ProviderAuthenticationError("401"), 401, "bad_key"),
        (lambda: RateLimitError("429"), 429, "rate_limited"),
        (lambda: httpx.ReadTimeout("timeout"), 504, "timeout"),
        (lambda: httpx.ConnectError("refused"), 503, "provider_unavailable"),
        (lambda: RuntimeError("boom"), 502, "provider_error"),
    ],
)
async def test_chat_message_returns_http_errors_and_no_canned_fallback(
    client_and_db, monkeypatch, exc_factory, expected_status, expected_code
):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class FailingProvider:
        model = "gpt-4o"

        async def complete(self, messages, model=None, json_mode=False):
            raise exc_factory()

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openai", "model": "gpt-4o", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FailingProvider())

    resp = await client.post(
        "/api/v1/chat/message",
        json={"thread_id": tid, "provider": "openai", "messages": [{"role": "user", "content": "Hello"}]},
    )
    assert resp.status_code == expected_status
    err = resp.json()["error"]
    assert err["code"] == expected_code
    assert err["provider"] == "openai"

    async with factory() as session:
        rows = (
            await session.execute(select(ChatMessageModel).where(ChatMessageModel.thread_id == tid))
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].role == "user"

    # Verify canned fallback text no longer exists anywhere in src/
    for py_file in Path("src").rglob("*.py"):
        assert "Analysis grounded in" not in py_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_chat_message_no_relevant_information_paper_mode_skips_llm(client_and_db, monkeypatch):
    client, _ = client_and_db
    llm_mock = AsyncMock(side_effect=AssertionError("LLM must not be called"))

    class FakeProvider:
        model = "gpt-4o"
        complete = llm_mock

    monkeypatch.setattr(
        routes_chat.rag_service,
        "answer_question",
        AsyncMock(
            return_value=SimpleNamespace(
                status="no_relevant_information",
                paper_title="Test Paper",
                citations=[],
                web_sources=[],
                external_search_used=False,
                mode="paper",
            )
        ),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    resp = await client.post(
        "/api/v1/chat/message",
        json={
            "paper_id": "paper-1",
            "mode": "paper",
            "messages": [{"role": "user", "content": "What is the secret?"}],
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "no_relevant_information"
    assert "couldn't find enough information" in data["response"].lower()
    llm_mock.assert_not_called()
