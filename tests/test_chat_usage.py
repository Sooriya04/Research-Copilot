"""
tests/test_chat_usage.py
File use: Tests per-message token usage, latency/TTFT tracking, OpenAI stream_options retry, thread usage aggregation, and SQLite migration.
- test_stream_reported_usage_stored_and_returned_in_done_and_listing: Verifies real Usage from stream_chat_ex is saved with estimated=False.
- test_stream_without_reported_usage_estimates_tokens_and_latency: Verifies estimated=True fallback and latency_ms >= first_token_ms.
- test_openai_stream_include_usage_400_retries_without_it: Verifies openai_stream_chat_ex retries once without stream_options on HTTP 400.
- test_cancelled_partial_response_stores_estimated_usage_and_latency: Verifies CancelledError saves partial completion tokens + latency_ms.
- test_no_relevant_information_guard_records_zero_tokens_without_llm: Verifies guard answer records 0 tokens, estimated=False, and skips LLM.
- test_regenerate_edit_old_rows_and_thread_usage_aggregation: Verifies usage on regenerate/edit, usage=None on legacy rows, /chat/message usage, and GET /threads/{id}/usage.
- test_chat_messages_usage_migration_on_old_schema: Verifies migrate_sqlite_columns adds all 7 usage/model columns on an older schema.
"""

import asyncio
import json
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.core.database import get_db, migrate_sqlite_columns, set_sqlite_pragma
from src.core.models import Base, ChatMessageModel
from src.providers.base import ChatMessage, Usage, openai_stream_chat_ex
from src.rag.service import PaperRAGService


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
    db_file = tmp_path / "chat_usage_test.db"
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
    routes_chat._ACTIVE_THREAD_GENERATIONS.clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        routes_chat._ACTIVE_THREAD_GENERATIONS.clear()
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_stream_reported_usage_stored_and_returned_in_done_and_listing(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class UsageStreamProvider:
        async def stream_chat_ex(self, messages, model=None, **kwargs):
            yield "Hello "
            yield "world"
            yield Usage(prompt_tokens=120, completion_tokens=45)

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "groq", "model": "llama-3.3-70b", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: UsageStreamProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "provider": "groq", "model": "llama-3.3-70b", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    done_ev = next(d for e, d in events if e == "done")
    assert done_ev["usage"]["prompt_tokens"] == 120
    assert done_ev["usage"]["completion_tokens"] == 45
    assert done_ev["usage"]["total_tokens"] == 165
    assert done_ev["usage"]["estimated"] is False
    assert isinstance(done_ev["usage"]["latency_ms"], int)
    assert done_ev["usage"]["latency_ms"] >= (done_ev["usage"]["first_token_ms"] or 0)

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert msgs[1]["provider"] == "groq"
    assert msgs[1]["model"] == "llama-3.3-70b"
    assert msgs[1]["usage"]["prompt_tokens"] == 120
    assert msgs[1]["usage"]["estimated"] is False


@pytest.mark.asyncio
async def test_stream_without_reported_usage_estimates_tokens_and_latency(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class NoUsageProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            await asyncio.sleep(0.01)
            yield "A" * 40

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "gemini-4-hydrogen-medium", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: NoUsageProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "messages": [{"role": "user", "content": "B" * 40}]},
    )
    done_ev = next(d for e, d in _parse_sse(resp.text) if e == "done")
    u = done_ev["usage"]
    from src.chat.budget import count_tokens

    assert u["estimated"] is True
    assert u["prompt_tokens"] == count_tokens("B" * 40)
    assert u["completion_tokens"] == count_tokens("A" * 40)
    assert u["latency_ms"] >= u["first_token_ms"]


@pytest.mark.asyncio
async def test_openai_stream_include_usage_400_retries_without_it(monkeypatch):
    seen_payloads = []

    class _FakeResp:
        def __init__(self, status_code, lines):
            self.status_code = status_code
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aread(self):
            return b"unsupported stream_options"

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            seen_payloads.append(dict(json))
            if "stream_options" in json:
                return _FakeResp(400, [])
            return _FakeResp(200, ['data: {"choices":[{"delta":{"content":"Ok"}}]}', "data: [DONE]"])

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    items = []
    async for item in openai_stream_chat_ex(
        "https://api.example.com/v1/chat/completions",
        {"Authorization": "Bearer x"},
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
    ):
        items.append(item)

    assert len(seen_payloads) == 2
    assert "stream_options" in seen_payloads[0]
    assert "stream_options" not in seen_payloads[1]
    assert items == ["Ok"]


@pytest.mark.asyncio
async def test_cancelled_partial_response_stores_estimated_usage_and_latency(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class CancelProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Partial text " * 4
            raise asyncio.CancelledError()

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CancelProvider())

    async with factory() as session:
        sse_resp = await routes_chat.chat_stream_endpoint(
            req=routes_chat.ChatStreamRequest(
                thread_id=tid,
                messages=[ChatMessage(role="user", content="Cancel me")],
            ),
            db=session,
        )
    gen = sse_resp.body_iterator
    await gen.__anext__()
    with pytest.raises(asyncio.CancelledError):
        await gen.__anext__()

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert msgs[1]["is_partial"] is True
    assert msgs[1]["usage"]["estimated"] is True
    assert msgs[1]["usage"]["completion_tokens"] > 0
    assert msgs[1]["usage"]["latency_ms"] >= 0


@pytest.mark.asyncio
async def test_no_relevant_information_guard_records_zero_tokens_without_llm(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=AsyncMock(return_value=[])),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_id": "p-1", "mode": "paper", "messages": [{"role": "user", "content": "Unknown"}]},
    )
    done_ev = next(d for e, d in _parse_sse(resp.text) if e == "done")
    assert done_ev["usage"]["prompt_tokens"] == 0
    assert done_ev["usage"]["completion_tokens"] == 0
    assert done_ev["usage"]["estimated"] is False
    assert done_ev["provider"] == "agy"


@pytest.mark.asyncio
async def test_regenerate_edit_old_rows_and_thread_usage_aggregation(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    # Insert a legacy row with NULL usage columns
    async with factory() as session:
        session.add(ChatMessageModel(thread_id=tid, role="assistant", content="Legacy"))
        await session.commit()

    class MixedProvider:
        async def complete_ex(self, messages, model=None, **kwargs):
            return "Sync reply", Usage(prompt_tokens=30, completion_tokens=10)

        async def stream_chat_ex(self, messages, model=None, **kwargs):
            yield "Streamed reply"
            yield Usage(prompt_tokens=50, completion_tokens=20)

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openrouter", "model": "claude", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: MixedProvider())

    # /chat/message returns usage
    m_resp = await client.post(
        "/api/v1/chat/message",
        json={"thread_id": tid, "messages": [{"role": "user", "content": "Q1"}]},
    )
    assert m_resp.status_code == 200
    assert m_resp.json()["usage"]["prompt_tokens"] == 30
    assert m_resp.json()["provider"] == "openrouter"

    # Regenerate records usage on new row
    r_resp = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert r_resp.status_code == 200
    r_done = next(d for e, d in _parse_sse(r_resp.text) if e == "done")
    assert r_done["usage"]["prompt_tokens"] == 50

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert msgs[0]["usage"] is None  # old legacy row
    user_id = msgs[1]["id"]

    # Edit records usage on new row
    e_resp = await client.put(f"/api/v1/chat/messages/{user_id}", json={"content": "Q1 edited"})
    assert e_resp.status_code == 200
    assert next(d for e, d in _parse_sse(e_resp.text) if e == "done")["usage"]["prompt_tokens"] == 50

    # Thread usage aggregation + 404 check
    u_resp = await client.get(f"/api/v1/chat/threads/{tid}/usage")
    assert u_resp.status_code == 200
    u_data = u_resp.json()
    assert u_data["messages"] == 2
    assert u_data["prompt_tokens"] == 50
    assert u_data["completion_tokens"] == 20
    assert u_data["estimated"] is False
    assert (await client.get("/api/v1/chat/threads/missing/usage")).status_code == 404


def test_chat_messages_usage_migration_on_old_schema(tmp_path):
    db_path = tmp_path / "legacy_usage.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL DEFAULT '')"
    )
    conn.commit()

    class _SyncConnWrapper:
        def __init__(self, raw):
            self.connection = raw

    migrate_sqlite_columns(_SyncConnWrapper(conn))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(chat_messages)").fetchall()}
    conn.close()
    for col in ("provider", "model", "prompt_tokens", "completion_tokens", "latency_ms", "first_token_ms", "usage_estimated"):
        assert col in cols
