"""
tests/test_chat_history_provider.py
File use: Tests provider passthrough, non-blocking cached credential resolution, conversation history slicing, and follow-up retrieval query expansion.
- test_select_history_cases: Verifies system-message filtering, max_turns limit, exclusion of final user turn, and empty/single-message inputs.
- test_build_retrieval_query_cases: Verifies short/referential follow-up expansion vs standalone and no-history questions.
- test_context_builder_places_history_before_final_context_message: Verifies [system, ...history, user_with_context] ordering.
- test_two_turn_paper_chat_rewrites_retrieval_and_passes_history: Verifies retriever gets combined query on turn 2 while LLM gets history + original question.
- test_provider_passthrough_never_instantiates_default_provider: Verifies provider='groq' in PaperRAGService never instantiates default provider.
- test_settings_save_invalidates_credential_cache: Verifies POST /api/v1/settings/providers clears cached key for immediate chat visibility.
- test_chat_stream_rag_does_not_call_sqlite3_connect_on_event_loop: Verifies async credential resolution never calls blocking sqlite3.connect on the event loop.
"""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.chat.history import build_retrieval_query, select_history
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base
from src.core.provider_settings import invalidate_provider_credentials_cache, resolve_provider_credentials
from src.providers.base import ChatMessage
from src.rag.context_builder import ContextBuilder
from src.rag.service import PaperRAGService


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_hist_prov_test.db"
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
    invalidate_provider_credentials_cache()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        invalidate_provider_credentials_cache()
        await test_engine.dispose()


def test_select_history_cases():
    assert select_history([]) == []
    assert select_history([ChatMessage(role="user", content="Only one")]) == []

    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="u1"),
        ChatMessage(role="assistant", content="a1"),
        ChatMessage(role="user", content="u2"),
        ChatMessage(role="assistant", content="a2"),
        ChatMessage(role="user", content="u3"),
    ]
    hist = select_history(msgs, max_turns=3)
    assert [(m.role, m.content) for m in hist] == [("assistant", "a1"), ("user", "u2"), ("assistant", "a2")]


@pytest.mark.parametrize(
    ("question", "history", "expect_combined"),
    [
        ("What is sparse attention?", [], False),
        ("Explain more", [ChatMessage(role="user", content="How does sparse attention work?")], True),
        ("What about its limitations on long benchmarks in practice?", [ChatMessage(role="user", content="Explain FlashAttention")], True),
        ("Compare convolutional neural networks and residual transformers across ImageNet classification benchmarks", [ChatMessage(role="user", content="First question")], False),
    ],
)
def test_build_retrieval_query_cases(question, history, expect_combined):
    out = build_retrieval_query(question, history)
    if expect_combined:
        assert out != question
        assert history[-1].content[:30] in out
        assert question in out
    else:
        assert out == question


def test_context_builder_places_history_before_final_context_message():
    cb = ContextBuilder()
    history = [
        ChatMessage(role="user", content="Turn 1 Q"),
        ChatMessage(role="assistant", content="Turn 1 A"),
    ]
    chunks = [{"chunk_id": "c1", "page_number": 2, "section": "Intro", "content": "Chunk text"}]
    msgs = cb.build_context(
        question="Turn 2 Q",
        retrieved_chunks=chunks,
        paper_title="Test Paper",
        history=history,
    )
    assert [m.role for m in msgs] == ["system", "user", "assistant", "user"]
    assert msgs[1].content == "Turn 1 Q"
    assert msgs[2].content == "Turn 1 A"
    assert "Chunk text" in msgs[3].content
    assert "Chunk text" not in msgs[1].content


@pytest.mark.asyncio
async def test_two_turn_paper_chat_rewrites_retrieval_and_passes_history(client_and_db, monkeypatch):
    client, _ = client_and_db
    seen_queries = []
    seen_llm_messages = []

    async def fake_retrieve(paper_id, query, db, top_k=None):
        seen_queries.append(query)
        return [{"chunk_id": "c1", "paper_id": paper_id, "chunk_index": 0, "content": "Evidence", "page_number": 1, "section": "Methods", "score": 0.9}]

    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=fake_retrieve),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    class CaptureProvider:
        async def stream_chat(self, messages, model=None, **kwargs):
            seen_llm_messages.append(messages)
            yield "Follow-up answer"

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "paper-1",
            "mode": "paper",
            "messages": [
                {"role": "user", "content": "How does sparse attention work?"},
                {"role": "assistant", "content": "It restricts attention windows."},
                {"role": "user", "content": "Explain that more"},
            ],
        },
    )
    assert resp.status_code == 200
    assert len(seen_queries) == 1
    assert "How does sparse attention work?" in seen_queries[0]
    assert "Explain that more" in seen_queries[0]

    sent = seen_llm_messages[0]
    assert [m.role for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[1].content == "How does sparse attention work?"
    assert "Question: Explain that more" in sent[3].content


@pytest.mark.asyncio
async def test_provider_passthrough_never_instantiates_default_provider(client_and_db, monkeypatch):
    _, factory = client_and_db
    seen_providers = []

    class FakeGroq:
        async def complete(self, messages, model=None, **kwargs):
            return "Groq reply"

    def fake_get_llm_provider(provider_name="", model="", **kwargs):
        seen_providers.append(provider_name)
        assert provider_name == "groq"
        return FakeGroq()

    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=AsyncMock(return_value=[{"chunk_id": "c1", "paper_id": "p1", "chunk_index": 0, "content": "ctx", "page_number": 1, "section": "Intro", "score": 0.9}])),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr("src.rag.service.get_llm_provider", fake_get_llm_provider)

    async with factory() as session:
        res = await svc.answer_question(
            paper_id="p1",
            question="Summarize",
            db=session,
            mode="paper",
            provider_name="groq",
        )
    assert res.answer == "Groq reply"
    assert seen_providers == ["groq"]


@pytest.mark.asyncio
async def test_settings_save_invalidates_credential_cache(client_and_db, monkeypatch):
    client, factory = client_and_db

    async def fake_get_saved(p_id):
        async with factory() as session:
            from sqlalchemy import select
            from src.core.models import UserSettingsModel
            row = (
                await session.execute(
                    select(UserSettingsModel).where(
                        UserSettingsModel.id == "default",
                        UserSettingsModel.provider_id == p_id,
                    )
                )
            ).scalar_one_or_none()
            if row:
                return {"provider_id": row.provider_id, "api_key": row.api_key, "base_url": row.base_url, "model": row.model}
        return None

    monkeypatch.setattr("src.core.provider_settings.get_saved_provider_config", fake_get_saved)

    first = await resolve_provider_credentials("groq")
    assert first["api_key"] != "new-groq-key-12345"

    save_resp = await client.post(
        "/api/v1/settings/providers",
        json={"provider_id": "groq", "api_key": "new-groq-key-12345", "model": "qwen"},
    )
    assert save_resp.status_code == 200

    second = await resolve_provider_credentials("groq")
    assert second["api_key"] == "new-groq-key-12345"


@pytest.mark.asyncio
async def test_chat_stream_rag_does_not_call_sqlite3_connect_on_event_loop(client_and_db, monkeypatch):
    client, _ = client_and_db

    def forbid_sqlite3(*args, **kwargs):
        raise AssertionError("Blocking sqlite3.connect must not be called on the async event loop")

    monkeypatch.setattr(sqlite3, "connect", forbid_sqlite3)

    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=AsyncMock(return_value=[{"chunk_id": "c1", "paper_id": "p1", "chunk_index": 0, "content": "ctx", "page_number": 1, "section": "Intro", "score": 0.9}])),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    class FakeAgy:
        async def stream_chat(self, messages, model=None, **kwargs):
            yield "Non-blocking reply"

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr("src.providers.factory.instantiate_llm_provider", lambda *a, **kw: FakeAgy())
    monkeypatch.setattr("src.api.routes_chat.instantiate_llm_provider", lambda *a, **kw: FakeAgy())
    monkeypatch.setattr("src.core.provider_settings.get_saved_provider_config", AsyncMock(return_value=None))

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"provider": "agy", "paper_id": "p1", "mode": "paper", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert resp.status_code == 200
    assert "Non-blocking reply" in resp.text
