"""
tests/test_chat_message_actions.py
File use: Tests regenerate, edit-and-resubmit, feedback, per-thread busy locking, and SQLite column migration for Research Chat.
- test_regenerate_replaces_assistant_without_duplicating_user_and_rag_citations: Verifies regenerate replaces assistant row, updates message_id, and preserves paper-RAG citations.
- test_regenerate_failure_before_delta_preserves_old_assistant: Verifies 401 pre-token failure keeps the old assistant message intact.
- test_regenerate_when_thread_ends_with_user_inserts_assistant: Verifies regenerate works when no trailing assistant row exists.
- test_regenerate_404_409_empty_and_busy_lock_lifecycle: Verifies 404, 409 nothing-to-regenerate, 409 busy, and lock release after cancel/error.
- test_edit_message_truncates_later_turns_updates_title_and_validates: Verifies atomic edit, truncation, history passed to LLM, auto-title vs user-renamed title, and 400 guards.
- test_feedback_crud_validation_and_listing: Verifies 1 / -1 / 0 feedback, 400/404 guards, comment limit, and persistence in GET /messages.
- test_chat_messages_migration_adds_feedback_columns_to_old_schema: Verifies migrate_sqlite_columns adds feedback and feedback_comment on an older schema.
"""

import asyncio
import json
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.core.database import get_db, migrate_sqlite_columns, set_sqlite_pragma
from src.core.models import Base
from src.providers.base import ProviderAuthenticationError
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
    db_file = tmp_path / "chat_actions_test.db"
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
async def test_regenerate_replaces_assistant_without_duplicating_user_and_rag_citations(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={"paper_id": "paper-1"})).json()["id"]

    svc = PaperRAGService(
        retriever=SimpleNamespace(
            retrieve=AsyncMock(
                return_value=[
                    {
                        "chunk_id": "c1",
                        "paper_id": "paper-1",
                        "chunk_index": 0,
                        "content": "Grounded chunk",
                        "page_number": 3,
                        "section": "Methods",
                        "score": 0.9,
                    }
                ]
            )
        ),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    reply_text = "First answer"

    class FakeProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield reply_text

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    r1 = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_id": "paper-1", "mode": "paper", "messages": [{"role": "user", "content": "Summarize"}]},
    )
    assert r1.status_code == 200
    old_id = next(d["message_id"] for e, d in _parse_sse(r1.text) if e == "done")

    reply_text = "Regenerated answer"
    r2 = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert r2.status_code == 200
    ev2 = _parse_sse(r2.text)
    done2 = next(d for e, d in ev2 if e == "done")
    assert done2["status"] == "completed"
    assert done2["message_id"] != old_id

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["id"] == done2["message_id"]
    assert msgs[1]["content"] == "Regenerated answer"
    assert len(msgs[1]["citations"]) == 1


@pytest.mark.asyncio
async def test_regenerate_failure_before_delta_preserves_old_assistant(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    fail_now = False

    class ToggleProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            if fail_now:
                raise ProviderAuthenticationError("HTTP 401")
            yield "Original answer"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openai", "model": "gpt-4o", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: ToggleProvider())

    await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "messages": [{"role": "user", "content": "Hello"}]},
    )

    fail_now = True
    r2 = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert r2.status_code == 200
    ev2 = _parse_sse(r2.text)
    assert [e[0] for e in ev2] == ["error", "done"]
    assert ev2[0][1]["code"] == "bad_key"
    assert ev2[1][1] == {"status": "error"}

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["content"] == "Original answer"


@pytest.mark.asyncio
async def test_regenerate_when_thread_ends_with_user_inserts_assistant(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class FailThenPass:
        calls = 0

        async def stream_chat(self, messages, model=None, **kwargs):
            FailThenPass.calls += 1
            if FailThenPass.calls == 1:
                raise ProviderAuthenticationError("401")
            yield "Recovered reply"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "openai", "model": "gpt-4o", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FailThenPass())

    await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "messages": [{"role": "user", "content": "Hi"}]},
    )
    msgs_before = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs_before) == 1 and msgs_before[0]["role"] == "user"

    r2 = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert r2.status_code == 200
    msgs_after = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs_after) == 2
    assert msgs_after[1]["content"] == "Recovered reply"


@pytest.mark.asyncio
async def test_regenerate_404_409_empty_and_busy_lock_lifecycle(client_and_db, monkeypatch):
    client, factory = client_and_db

    r404 = await client.post("/api/v1/chat/threads/missing-tid/regenerate", json={})
    assert r404.status_code == 404

    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    r409_empty = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert r409_empty.status_code == 409
    assert r409_empty.json()["error"]["code"] == "invalid_request"

    # Seed one user message
    started = asyncio.Event()
    release = asyncio.Event()
    mode_flag = "hold"

    class ControlledProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            if mode_flag == "hold":
                started.set()
                yield "part"
                await release.wait()
                raise asyncio.CancelledError()
            yield "ok"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: ControlledProvider())

    # Insert initial user message via /stream (fast pass)
    mode_flag = "pass"
    await client.post("/api/v1/chat/stream", json={"thread_id": tid, "messages": [{"role": "user", "content": "Q1"}]})

    # Hold a regeneration open directly via endpoint generator
    mode_flag = "hold"
    async with factory() as session:
        sse_resp = await routes_chat.regenerate_chat_thread(tid, routes_chat.RegenerateRequest(), db=session)
    gen = sse_resp.body_iterator
    await gen.__anext__()
    await started.wait()

    # Second concurrent regenerate must return 409 busy
    busy_resp = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert busy_resp.status_code == 409
    assert busy_resp.json()["error"]["code"] == "busy"

    # Release and cancel -> busy lock must be freed
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await gen.__anext__()
    assert tid not in routes_chat._ACTIVE_THREAD_GENERATIONS

    mode_flag = "pass"
    after_cancel = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert after_cancel.status_code == 200


@pytest.mark.asyncio
async def test_edit_message_truncates_later_turns_updates_title_and_validates(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    seen_llm_msgs = []

    class CaptureProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            seen_llm_msgs.append(messages)
            yield f"Reply to {messages[-1].content}"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    # Turn 1 and Turn 2
    await client.post("/api/v1/chat/stream", json={"thread_id": tid, "messages": [{"role": "user", "content": "Old first question"}]})
    await client.post(
        "/api/v1/chat/stream",
        json={
            "thread_id": tid,
            "messages": [
                {"role": "user", "content": "Old first question"},
                {"role": "assistant", "content": "Reply to Old first question"},
                {"role": "user", "content": "Turn 2 question"},
            ],
        },
    )

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 4
    first_user_id = msgs[0]["id"]
    first_assistant_id = msgs[1]["id"]

    # Validation guards
    assert (await client.put(f"/api/v1/chat/messages/{first_assistant_id}", json={"content": "nope"})).status_code == 400
    assert (await client.put(f"/api/v1/chat/messages/{first_user_id}", json={"content": "   "})).status_code == 400

    # Edit first user message -> truncates turns 2..4 and re-derives auto title
    edit_resp = await client.put(
        f"/api/v1/chat/messages/{first_user_id}",
        json={"content": "New first question"},
    )
    assert edit_resp.status_code == 200
    assert seen_llm_msgs[-1][-1].content == "New first question"

    msgs_after = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs_after) == 2
    assert msgs_after[0]["content"] == "New first question"
    assert msgs_after[1]["content"] == "Reply to New first question"

    threads = (await client.get("/api/v1/chat/threads")).json()["threads"]
    assert threads[0]["title"] == "New first question"

    # User-renamed title must NOT be overwritten on subsequent edit
    await client.patch(f"/api/v1/chat/threads/{tid}", json={"title": "Custom Research Title"})
    await client.put(f"/api/v1/chat/messages/{first_user_id}", json={"content": "Third edit"})
    threads2 = (await client.get("/api/v1/chat/threads")).json()["threads"]
    assert threads2[0]["title"] == "Custom Research Title"


@pytest.mark.asyncio
async def test_feedback_crud_validation_and_listing(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class SimpleProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Answer"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: SimpleProvider())

    await client.post("/api/v1/chat/stream", json={"thread_id": tid, "messages": [{"role": "user", "content": "Q1"}]})
    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    user_id, asst_id = msgs[0]["id"], msgs[1]["id"]

    assert (await client.post("/api/v1/chat/messages/999999/feedback", json={"value": 1})).status_code == 404
    assert (await client.post(f"/api/v1/chat/messages/{user_id}/feedback", json={"value": 1})).status_code == 400
    assert (await client.post(f"/api/v1/chat/messages/{asst_id}/feedback", json={"value": 1, "comment": "x" * 1001})).status_code == 400

    f1 = await client.post(f"/api/v1/chat/messages/{asst_id}/feedback", json={"value": 1, "comment": "Great!"})
    assert f1.status_code == 200
    assert f1.json() == {"id": asst_id, "feedback": 1, "comment": "Great!"}

    listed = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert listed[1]["feedback"] == 1
    assert listed[0]["feedback"] is None

    f2 = await client.post(f"/api/v1/chat/messages/{asst_id}/feedback", json={"value": -1})
    assert f2.json()["feedback"] == -1

    f0 = await client.post(f"/api/v1/chat/messages/{asst_id}/feedback", json={"value": 0})
    assert f0.json() == {"id": asst_id, "feedback": None, "comment": None}


def test_chat_messages_migration_adds_feedback_columns_to_old_schema(tmp_path):
    db_path = tmp_path / "legacy_schema.db"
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
    assert "feedback" in cols
    assert "feedback_comment" in cols
