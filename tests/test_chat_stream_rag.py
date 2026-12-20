"""
tests/test_chat_stream_rag.py
File use: Tests single-paper RAG integration inside /api/v1/chat/stream (modes, SSE event order, persistence, and error handling).
- _parse_sse: Parses CRLF/LF SSE event streams into (event_name, parsed_json) pairs.
- _build_mock_rag_service: Constructs a PaperRAGService with mocked ingestion, retriever, graph, and Searqon client.
- test_chat_stream_rag_event_order_and_persistence: Verifies status* -> sources -> delta+ -> done order and persisted message_id/citations/mode.
- test_chat_stream_rag_mode_paper_skips_web: Verifies mode=paper never calls Searqon and emits no searching_web status.
- test_chat_stream_rag_mode_research_calls_web: Verifies mode=research calls Searqon, emits searching_web, and populates web_sources.
- test_chat_stream_rag_mode_auto_routing_reasons: Verifies 'latest' triggers web search while 'what is in the abstract' does not, with non-empty router_reason.
- test_chat_stream_rag_no_relevant_information_skips_llm: Verifies guard delta + persistence without calling the LLM.
- test_chat_stream_rag_partial_cancel_persists_citations: Verifies mid-stream failure/cancel saves partial text alongside citations and web_sources.
- test_chat_stream_invalid_mode_returns_invalid_request: Verifies invalid mode emits error invalid_request + done(error).
- test_chat_stream_prepare_failure_emits_error_without_persisting_assistant: Verifies prepare() exception emits error + done(error) with no assistant row saved.
- test_chat_stream_without_paper_id_emits_only_delta_and_done: Verifies regression behavior when no paper_id is provided.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, ChatMessageModel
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


def _build_mock_rag_service(*, chunks=None, web_results=None, graph_empty=True):
    ingestion = SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True))
    retriever = SimpleNamespace(
        retrieve=AsyncMock(
            return_value=chunks
            if chunks is not None
            else [
                {
                    "chunk_id": "c1",
                    "paper_id": "paper-1",
                    "chunk_index": 0,
                    "content": "Sparse attention reduces memory usage [p.4].",
                    "page_number": 4,
                    "section": "Methods",
                    "score": 0.92,
                    "retrieval_source": "sqlite",
                    "fetch_latency_ms": 1.2,
                }
            ]
        )
    )
    graph_retriever = SimpleNamespace(
        graph_search=AsyncMock(
            return_value={"entities": [], "relationships": [], "evidence": []}
            if graph_empty
            else {
                "entities": [{"id": "e1"}],
                "relationships": [{"source_name": "A", "target_name": "B", "label": "USES", "page": 2}],
                "evidence": [],
            }
        )
    )
    searqon = SimpleNamespace(
        search=AsyncMock(
            return_value=web_results
            if web_results is not None
            else [
                SimpleNamespace(
                    title="Follow-up 2025 Benchmark",
                    url="https://arxiv.org/abs/2501.00001",
                    domain="arxiv.org",
                    source="searqon",
                    snippet="Newer results.",
                    published_at="2025-01-10",
                )
            ]
        )
    )
    svc = PaperRAGService(
        retriever=retriever,
        ingestion_service=ingestion,
        graph_retriever=graph_retriever,
        searqon_client=searqon,
        active_cache=False,
    )
    return svc, searqon


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_stream_rag_test.db"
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
async def test_chat_stream_rag_event_order_and_persistence(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    svc, _ = _build_mock_rag_service()

    class FakeProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Grounded "
            yield "answer [p.4]."

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "gemini-4-hydrogen-medium", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "thread_id": tid,
            "paper_id": "paper-1",
            "mode": "paper",
            "messages": [{"role": "user", "content": "Explain the method"}],
        },
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    names = [e[0] for e in events]

    sources_idx = names.index("sources")
    first_delta_idx = names.index("delta")
    done_idx = names.index("done")
    assert sources_idx < first_delta_idx < done_idx
    assert all(n == "status" for n in names[:sources_idx])
    assert events[done_idx][1]["status"] == "completed"
    assert events[done_idx][1]["provider"] == "agy"
    assert events[done_idx][1]["model"] == "gemini-4-hydrogen-medium"
    msg_id = events[done_idx][1]["message_id"]
    assert isinstance(msg_id, int)

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["id"] == msg_id
    assert msgs[1]["mode"] == "paper"
    assert len(msgs[1]["citations"]) == 1
    assert msgs[1]["citations"][0]["chunk_id"] == "c1"


@pytest.mark.asyncio
async def test_chat_stream_rag_mode_paper_skips_web(client_and_db, monkeypatch):
    client, _ = client_and_db
    svc, searqon = _build_mock_rag_service()

    class FakeProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Paper only."

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "paper-1",
            "mode": "paper",
            "messages": [{"role": "user", "content": "What are the latest 2025 SOTA results?"}],
        },
    )
    events = _parse_sse(resp.text)
    searqon.search.assert_not_called()
    assert not any(ev == "status" and data.get("stage") == "searching_web" for ev, data in events)


@pytest.mark.asyncio
async def test_chat_stream_rag_mode_research_calls_web(client_and_db, monkeypatch):
    client, _ = client_and_db
    svc, searqon = _build_mock_rag_service()

    class FakeProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Research reply."

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "paper-1",
            "mode": "research",
            "messages": [{"role": "user", "content": "Explain the architecture"}],
        },
    )
    events = _parse_sse(resp.text)
    searqon.search.assert_called_once()
    assert any(ev == "status" and data.get("stage") == "searching_web" for ev, data in events)
    sources_ev = next(data for ev, data in events if ev == "sources")
    assert sources_ev["mode_used"] == "research"
    assert len(sources_ev["web_sources"]) == 1


@pytest.mark.asyncio
async def test_chat_stream_rag_mode_auto_routing_reasons(client_and_db, monkeypatch):
    client, _ = client_and_db
    svc, searqon = _build_mock_rag_service()

    class FakeProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "ok"

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: FakeProvider())

    r1 = await client.post(
        "/api/v1/chat/stream",
        json={"paper_id": "paper-1", "mode": "auto", "messages": [{"role": "user", "content": "What are the latest baselines?"}]},
    )
    ev1 = _parse_sse(r1.text)
    s1 = next(d for e, d in ev1 if e == "sources")
    assert searqon.search.call_count == 1
    assert s1["mode_used"] == "research"
    assert s1["router_reason"]

    r2 = await client.post(
        "/api/v1/chat/stream",
        json={"paper_id": "paper-1", "mode": "auto", "messages": [{"role": "user", "content": "What is in the abstract?"}]},
    )
    ev2 = _parse_sse(r2.text)
    s2 = next(d for e, d in ev2 if e == "sources")
    assert searqon.search.call_count == 1
    assert s2["mode_used"] == "paper"
    assert s2["router_reason"]


@pytest.mark.asyncio
async def test_chat_stream_rag_no_relevant_information_skips_llm(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    svc, _ = _build_mock_rag_service(chunks=[], web_results=[], graph_empty=True)
    stream_mock = AsyncMock(side_effect=AssertionError("LLM must not be called"))

    class GuardProvider:
        stream_chat = stream_mock

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: GuardProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_id": "paper-1", "mode": "paper", "messages": [{"role": "user", "content": "Unknown"}]},
    )
    events = _parse_sse(resp.text)
    stream_mock.assert_not_called()
    assert any(e == "delta" and "couldn't find enough information" in d["content"].lower() for e, d in events)
    assert events[-1][0] == "done"

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert "couldn't find enough information" in msgs[1]["content"].lower()


@pytest.mark.asyncio
async def test_chat_stream_rag_partial_cancel_persists_citations(client_and_db, monkeypatch):
    client, _ = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    svc, _ = _build_mock_rag_service()

    class PartialFailProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Half "
            raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: PartialFailProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_id": "paper-1", "mode": "research", "messages": [{"role": "user", "content": "Explain"}]},
    )
    events = _parse_sse(resp.text)
    assert events[-2][0] == "error"
    assert events[-1] == ("done", {"status": "partial"})

    msgs = (await client.get(f"/api/v1/chat/threads/{tid}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["content"] == "Half "
    assert msgs[1]["is_partial"] is True
    assert len(msgs[1]["citations"]) == 1
    assert len(msgs[1]["web_sources"]) == 1


@pytest.mark.asyncio
async def test_chat_stream_invalid_mode_returns_invalid_request(client_and_db):
    client, _ = client_and_db
    resp = await client.post(
        "/api/v1/chat/stream",
        json={"mode": "bogus", "messages": [{"role": "user", "content": "Hi"}]},
    )
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["error", "done"]
    assert events[0][1]["code"] == "invalid_request"
    assert events[1][1] == {"status": "error"}


@pytest.mark.asyncio
async def test_chat_stream_prepare_failure_emits_error_without_persisting_assistant(client_and_db, monkeypatch):
    client, factory = client_and_db
    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]

    broken_svc = SimpleNamespace(prepare=AsyncMock(side_effect=RuntimeError("SQLite failure")))
    monkeypatch.setattr(routes_chat, "rag_service", broken_svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_id": "paper-1", "messages": [{"role": "user", "content": "Hi"}]},
    )
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["error", "done"]
    assert events[0][1]["code"] == "provider_error"
    assert events[0][1]["message"] == "Couldn't read the paper context"
    assert events[1][1] == {"status": "error"}

    async with factory() as session:
        rows = (await session.execute(select(ChatMessageModel).where(ChatMessageModel.thread_id == tid))).scalars().all()
        assert len(rows) == 1
        assert rows[0].role == "user"


@pytest.mark.asyncio
async def test_chat_stream_without_paper_id_emits_only_delta_and_done(client_and_db, monkeypatch):
    client, _ = client_and_db

    class PlainProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Plain "
            yield "reply"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: PlainProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"mode": "auto", "messages": [{"role": "user", "content": "Hi"}]},
    )
    events = _parse_sse(resp.text)
    assert [e[0] for e in events] == ["delta", "delta", "done"]
    assert events[-1][1]["status"] == "completed"
