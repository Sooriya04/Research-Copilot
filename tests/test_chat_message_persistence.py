import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, ChatMessageModel, ChatThreadModel


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_persist_test.db"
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


@pytest.mark.asyncio
async def test_chat_message_persists_user_before_and_assistant_after_and_autotitles(client_and_db, monkeypatch):
    client, factory = client_and_db

    # Create thread with default title and old updated_at
    created = (await client.post("/api/v1/chat/threads", json={})).json()
    tid = created["id"]
    old_ts = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    async with factory() as session:
        t = await session.get(ChatThreadModel, tid)
        t.updated_at = old_ts
        await session.commit()

    user_prompt = (
        "Explain how connectome-constrained neural networks use Hebbian plasticity "
        "for online adaptation without backpropagation"
    )
    observed_user_saved_before_generation = False

    class FakeProvider:
        model = "fake-model"

        async def complete(self, messages, model=None, json_mode=False):
            nonlocal observed_user_saved_before_generation
            async with factory() as check_session:
                rows = (
                    await check_session.execute(
                        select(ChatMessageModel).where(ChatMessageModel.thread_id == tid)
                    )
                ).scalars().all()
                if len(rows) == 1 and rows[0].role == "user" and rows[0].content == user_prompt:
                    observed_user_saved_before_generation = True
            return "Hebbian updates adjust edge weights locally based on co-activation."

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "fake-model"}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    resp = await client.post(
        "/api/v1/chat/message",
        json={
            "thread_id": tid,
            "paper_title": "CCNN Architecture",
            "mode": "research",
            "messages": [{"role": "user", "content": user_prompt}],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert observed_user_saved_before_generation is True

    # Verify messages, title generation (<= 60 chars), and updated_at bump
    msgs_resp = await client.get(f"/api/v1/chat/threads/{tid}/messages")
    assert msgs_resp.status_code == 200
    msgs = msgs_resp.json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[0]["content"] == user_prompt
    assert msgs[1]["role"] == "assistant"
    assert "Hebbian updates" in msgs[1]["content"]
    assert msgs[1]["paper_referenced"] == "CCNN Architecture"
    assert msgs[1]["mode"] == "research"
    assert msgs[1]["is_partial"] is False

    async with factory() as session:
        t = await session.get(ChatThreadModel, tid)
        assert t.title != "New Chat"
        assert len(t.title) <= 60
        assert t.title.endswith("...")
        t_updated = t.updated_at.replace(tzinfo=timezone.utc) if t.updated_at.tzinfo is None else t.updated_at
        assert t_updated > old_ts

    # Second turn should NOT overwrite auto-generated title
    saved_title = t.title
    resp2 = await client.post(
        "/api/v1/chat/message",
        json={
            "thread_id": tid,
            "messages": [
                {"role": "user", "content": user_prompt},
                {"role": "assistant", "content": "Hebbian updates adjust edge weights locally based on co-activation."},
                {"role": "user", "content": "Second question"},
            ],
        },
    )
    assert resp2.status_code == 200
    async with factory() as session:
        t2 = await session.get(ChatThreadModel, tid)
        assert t2.title == saved_title
    msgs2 = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs2) == 4


@pytest.mark.asyncio
async def test_chat_message_rag_persists_citations_and_web_sources(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={"title": "Custom Title"})).json()["id"]

    rag_result = SimpleNamespace(
        status="success",
        answer="Grounded RAG answer [1].",
        paper_title="Malecns Connectome",
        citations=[{"page": 4, "excerpt": "930k edges"}],
        web_sources=[{"title": "FlyWire", "url": "https://flywire.ai"}],
        external_search_used=True,
        mode="paper",
    )
    monkeypatch.setattr(routes_chat.rag_service, "answer_question", AsyncMock(return_value=rag_result))

    resp = await client.post(
        "/api/v1/chat/message",
        json={
            "thread_id": tid,
            "paper_id": "paper-123",
            "mode": "paper",
            "messages": [{"role": "user", "content": "How many edges?"}],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["citations"] == [{"page": 4, "excerpt": "930k edges"}]

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["citations"] == [{"page": 4, "excerpt": "930k edges"}]
    assert msgs[1]["web_sources"] == [{"title": "FlyWire", "url": "https://flywire.ai"}]
    assert msgs[1]["paper_referenced"] == "Malecns Connectome"
    assert msgs[1]["mode"] == "paper"


@pytest.mark.asyncio
async def test_chat_message_and_stream_missing_thread_and_no_thread_compat(client_and_db, monkeypatch):
    client, factory = client_and_db

    # Missing thread_id -> 404 for both /message and /stream
    assert (
        await client.post(
            "/api/v1/chat/message",
            json={"thread_id": "nonexistent", "messages": [{"role": "user", "content": "hi"}]},
        )
    ).status_code == 404
    assert (
        await client.post(
            "/api/v1/chat/stream",
            json={"thread_id": "nonexistent", "messages": [{"role": "user", "content": "hi"}]},
        )
    ).status_code == 404

    class FakeStreamProvider:
        model = "fake-model"

        async def complete(self, messages, model=None, json_mode=False):
            return "Stateless reply"

        async def stream_chat(self, messages, model=None):
            yield "Hello "
            yield "world"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "fake-model"}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeStreamProvider())

    # No thread_id -> existing behavior preserved, nothing written to DB
    r_msg = await client.post(
        "/api/v1/chat/message",
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_msg.status_code == 200
    assert r_msg.json()["response"] == "Stateless reply"

    r_stream = await client.post(
        "/api/v1/chat/stream",
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_stream.status_code == 200
    assert "Hello " in r_stream.text and "completed" in r_stream.text

    async with factory() as session:
        msg_count = (await session.execute(select(ChatMessageModel))).scalars().all()
        assert msg_count == []


@pytest.mark.asyncio
async def test_chat_stream_persists_final_response_with_citations_and_web_sources(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    class FakeStreamProvider:
        model = "fake-model"

        async def stream_chat(self, messages, model=None):
            yield "Part 1. "
            yield "Part 2."

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "fake-model"}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeStreamProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "thread_id": tid,
            "paper_referenced": "SmolLM2",
            "citations": [{"page": 1, "excerpt": "360M params"}],
            "web_sources": [{"title": "HF", "url": "https://huggingface.co"}],
            "mode": "paper",
            "messages": [{"role": "user", "content": "Summarize SmolLM2"}],
        },
    )
    assert resp.status_code == 200
    assert "Part 1. " in resp.text
    assert "Part 2." in resp.text
    assert '"status": "completed"' in resp.text

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"] == "Part 1. Part 2."
    assert msgs[1]["citations"] == [{"page": 1, "excerpt": "360M params"}]
    assert msgs[1]["web_sources"] == [{"title": "HF", "url": "https://huggingface.co"}]
    assert msgs[1]["paper_referenced"] == "SmolLM2"
    assert msgs[1]["mode"] == "paper"
    assert msgs[1]["is_partial"] is False

    async with factory() as session:
        t = await session.get(ChatThreadModel, tid)
        assert t.title == "Summarize SmolLM2"


@pytest.mark.asyncio
async def test_chat_stream_aborted_persists_partial_response_with_partial_metadata(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={"title": "Abort Test"})).json()["id"]

    class AbortingStreamProvider:
        model = "fake-model"

        async def stream_chat(self, messages, model=None):
            yield "Partial chunk 1. "
            yield "Partial chunk 2."
            raise RuntimeError("client disconnected mid-stream")

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "fake-model"}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: AbortingStreamProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "thread_id": tid,
            "mode": "research",
            "messages": [{"role": "user", "content": "Stream then abort"}],
        },
    )
    assert resp.status_code == 200
    assert "event: error" in resp.text
    assert '"status": "partial"' in resp.text

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"] == "Partial chunk 1. Partial chunk 2."
    assert msgs[1]["mode"] == "research:partial"
    assert msgs[1]["is_partial"] is True


@pytest.mark.asyncio
async def test_chat_stream_cancelled_error_persists_partial_without_duplicates(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={"title": "Cancel Test"})).json()["id"]

    class CancellingStreamProvider:
        model = "fake-model"

        async def stream_chat(self, messages, model=None):
            yield "Chunk before cancel"
            raise asyncio.CancelledError()

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "fake-model"}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CancellingStreamProvider())

    async with factory() as session:
        sse_resp = await routes_chat.chat_stream_endpoint(
            req=routes_chat.ChatStreamRequest(
                thread_id=tid,
                messages=[routes_chat.ChatMessage(role="user", content="Cancel mid-stream")],
            ),
            db=session,
        )

    gen = sse_resp.body_iterator
    first_event = await gen.__anext__()
    assert "Chunk before cancel" in first_event["data"]
    with pytest.raises(asyncio.CancelledError):
        await gen.__anext__()

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user"
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["content"] == "Chunk before cancel"
    assert msgs[1]["mode"] == "partial"
    assert msgs[1]["is_partial"] is True


@pytest.mark.asyncio
async def test_chat_message_handles_database_failure_cleanly(client_and_db):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={"title": "DB Error Test"})).json()["id"]

    with patch.object(AsyncSession, "commit", AsyncMock(side_effect=SQLAlchemyError("disk full"))):
        resp = await client.post(
            "/api/v1/chat/message",
            json={
                "thread_id": tid,
                "messages": [{"role": "user", "content": "Trigger DB failure"}],
            },
        )
    assert resp.status_code == 500
    assert "persist" in resp.json()["detail"].lower()
