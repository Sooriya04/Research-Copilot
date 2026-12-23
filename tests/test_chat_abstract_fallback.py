"""Tests for Task I1: abstract_only/title_only fallback, paper_not_found semantics, multi-paper mix, and full-text regression."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.core.database import Base, get_db
from src.core.models import PaperChunkModel, PaperDocumentModel, WorkspaceModel
from src.papers.identity import clear_resolve_cache
from src.providers.base import BaseLLMProvider
from src.rag.context_builder import ContextBuilder
from src.rag.retriever import HybridRetriever
from src.rag.service import PaperRAGService


def _parse_sse(raw_text: str):
    events = []
    for block in raw_text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


@pytest_asyncio.fixture
async def client_and_db(tmp_path):
    clear_resolve_cache()
    db_file = tmp_path / "chat_fallback.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    app = FastAPI()
    app.include_router(routes_chat.router)

    async def override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, factory
    clear_resolve_cache()
    await engine.dispose()


@pytest.mark.asyncio
async def test_single_paper_abstract_only_and_title_only_skip_embedder(client_and_db, monkeypatch):
    client, factory = client_and_db
    ws_state = {
        "top_papers": [
            {
                "id": "https://openalex.org/W4412945475",
                "title": "EfficientQAT",
                "year": 2025,
                "authors": ["Mengzhao Chen"],
                "abstract": "EfficientQAT introduces Block-AP and E2E-QP for low-bit quantization-aware training of LLMs.",
            },
            {
                "id": "https://openalex.org/W9999999999",
                "title": "Short Abstract Paper",
                "abstract": "Too short.",
            },
        ]
    }
    async with factory() as session:
        session.add(WorkspaceModel(id="ws-1", title="QAT", state_json=json.dumps(ws_state)))
        await session.commit()

    embed_mock = AsyncMock(return_value=[1.0, 0.0])
    retrieve_mock = AsyncMock(return_value=[])
    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=retrieve_mock, embedding_provider=SimpleNamespace(embed_text=embed_mock)),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=False)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr(routes_chat, "rag_service", svc)

    seen_prompts = []

    class CaptureProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            seen_prompts.append(messages)
            return "Grounded in abstract [p.1 · Abstract]."

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            seen_prompts.append(messages)
            yield "Grounded in abstract [p.1 · Abstract]."

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    # 1. abstract_only
    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "https://openalex.org/W4412945475",
            "mode": "paper",
            "messages": [{"role": "user", "content": "What are the limitations?"}],
        },
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    assert not any(e == "error" for e, _ in events)
    assert any(e == "status" and "abstract" in d.get("message", "").lower() for e, d in events)
    src = next(d for e, d in events if e == "sources")
    assert len(src["paper_states"]) == 1
    ps0 = src["paper_states"][0]
    assert ps0["paper_id"] == "https://openalex.org/W4412945475"
    assert ps0["state"] == "abstract_only"
    assert ps0["title"] == "EfficientQAT"
    assert ps0["ingest"]["state"] == "queued"
    assert src["citations"][0]["evidence_level"] == "abstract_only"
    assert "only the title and abstract are available" in seen_prompts[0][0].content
    assert "Block-AP" in seen_prompts[0][-1].content
    assert embed_mock.await_count == 0
    assert retrieve_mock.await_count == 0

    # 2. title_only (<40 chars abstract)
    resp2 = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_id": "https://openalex.org/W9999999999",
            "mode": "paper",
            "messages": [{"role": "user", "content": "Summarize this"}],
        },
    )
    events2 = _parse_sse(resp2.text)
    src2 = next(d for e, d in events2 if e == "sources")
    assert src2["paper_states"][0]["state"] == "title_only"
    assert src2["citations"][0]["evidence_level"] == "title_only"


@pytest.mark.asyncio
async def test_unresolvable_paper_returns_paper_not_found_non_retryable(client_and_db, monkeypatch):
    client, _ = client_and_db
    llm_called = False

    class NeverCallProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            nonlocal llm_called
            llm_called = True
            return "should not happen"

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            nonlocal llm_called
            llm_called = True
            yield "should not happen"

    svc = PaperRAGService(
        retriever=SimpleNamespace(retrieve=AsyncMock(return_value=[])),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=False)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: NeverCallProvider())

    # Stream: error(paper_not_found, retryable=False) + done(error), no status/sources
    s_resp = await client.post(
        "/api/v1/chat/stream",
        json={"paper_id": "ghost-paper-999", "mode": "paper", "messages": [{"role": "user", "content": "Hi"}]},
    )
    evs = _parse_sse(s_resp.text)
    assert [e for e, _ in evs] == ["error", "done"]
    assert evs[0][1]["code"] == "paper_not_found"
    assert evs[0][1]["retryable"] is False
    assert evs[1][1]["status"] == "error"

    # Sync /chat/message: 404 JSON, no LLM call, no fall-through
    m_resp = await client.post(
        "/api/v1/chat/message",
        json={"paper_id": "ghost-paper-999", "mode": "paper", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert m_resp.status_code == 404
    assert m_resp.json()["error"]["code"] == "paper_not_found"
    assert m_resp.json()["error"]["retryable"] is False
    assert llm_called is False


@pytest.mark.asyncio
async def test_multi_paper_mix_and_full_text_prompt_regression(client_and_db, monkeypatch):
    client, factory = client_and_db
    ws_state = {
        "top_papers": [
            {
                "id": "abs-only-p2",
                "title": "Abstract Only Paper",
                "abstract": "This abstract describes an efficient pruning method that cuts FLOPs by 40 percent.",
            }
        ]
    }
    async with factory() as session:
        session.add(PaperDocumentModel(id="idx-p1", title="Indexed Paper", page_count=3))
        session.add(
            PaperChunkModel(
                id="idx-p1_c0",
                paper_id="idx-p1",
                chunk_index=0,
                content="Indexed pruning method details on page 2.",
                page_number=2,
                section="Method",
                token_count=10,
                embedding_json=[1.0, 0.0],
            )
        )
        session.add(WorkspaceModel(id="ws-mix", title="Mix", state_json=json.dumps(ws_state)))
        await session.commit()

    async def fake_ensure(pid, db):
        return pid == "idx-p1"

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=fake_ensure),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )
    monkeypatch.setattr(routes_chat, "rag_service", svc)

    seen_prompts = []

    class CaptureProvider(BaseLLMProvider):
        async def complete(self, messages, model=None, temperature=0.7, **kwargs):
            return "ok"

        async def stream_chat(self, messages, model=None, temperature=0.7, **kwargs):
            seen_prompts.append(messages)
            yield "ok"

    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    # Multi-paper: 1 indexed + 1 abstract-only + 1 missing
    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_ids": ["idx-p1", "abs-only-p2", "missing-p3"],
            "mode": "paper",
            "messages": [{"role": "user", "content": "Compare pruning"}],
        },
    )
    events = _parse_sse(resp.text)
    src = next(d for e, d in events if e == "sources")
    assert [s["paper_id"] for s in src["skipped_papers"]] == ["missing-p3"]
    states_by_id = {ps["paper_id"]: ps["state"] for ps in src["paper_states"]}
    assert states_by_id == {
        "idx-p1": "full_text",
        "abs-only-p2": "abstract_only",
        "missing-p3": "missing",
    }
    abs_cits = [c for c in src["citations"] if c["paper_id"] == "abs-only-p2"]
    idx_cits = [c for c in src["citations"] if c["paper_id"] == "idx-p1"]
    assert len(abs_cits) == 1 and abs_cits[0]["evidence_level"] == "abstract_only"
    assert len(idx_cits) == 1 and idx_cits[0]["evidence_level"] == "full_text"
    assert "P2 ('Abstract Only Paper')" in seen_prompts[0][0].content

    # Regression: indexed-only single paper has NO NOTE block and byte-identical ContextBuilder prompt
    async with factory() as session:
        prep = await svc.prepare(question="Compare pruning", paper_id="idx-p1", db=session, mode="paper")
    assert "only the title and abstract are available" not in prep.messages[0].content
    cb = ContextBuilder()
    baseline = cb.build_context("Compare pruning", prep.merged_chunks, paper_title="Indexed Paper")
    assert [m.model_dump() for m in prep.messages] == [m.model_dump() for m in baseline]
    assert prep.citations[0].evidence_level == "full_text"
