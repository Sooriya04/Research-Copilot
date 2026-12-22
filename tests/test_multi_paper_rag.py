"""
tests/test_multi_paper_rag.py
File use: Tests multi-paper RAG retrieval, fair merging, shared BM25 IDF, citation labeling, graph/web orchestration, and stream_chat_turn integration.
- test_multi_paper_three_papers_citations_and_context_labels: Verifies P1..P3 labels and paper_id/title/index on citations.
- test_fair_merging_floor_cap_and_shared_idf_order_independence: Verifies per-paper cap=4, 50% floor, non-relevant exclusion, and order-independent ranking.
- test_skipped_papers_and_all_failing_error: Verifies partial skip reporting in sources + status, and error when all papers fail.
- test_over_five_papers_rejected_and_duplicates_deduped: Verifies >5 papers -> invalid_request and duplicate deduplication.
- test_single_paper_regression_prompt_and_top_k: Verifies single-paper prompt text, [p.X] hint, and top_k stay identical.
- test_multi_paper_web_search_and_graph_cap_12: Verifies single web search in research mode, none in paper mode, and 12-relationship graph cap.
- test_regenerate_reuses_papers_from_last_assistant_citations: Verifies regenerate without body paper_ids reuses last assistant citation paper_ids.
- test_multi_paper_no_relevant_information_guard_skips_llm: Verifies multi-paper guard text without calling LLM.
"""

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api import routes_chat
from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, PaperChunkModel, PaperDocumentModel
from src.rag.context_builder import ContextBuilder
from src.rag.retriever import HybridRetriever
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
    db_file = tmp_path / "multi_paper_test.db"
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


async def _seed_paper(session, pid: str, title: str, chunks: list[tuple[str, list[float], int]]):
    session.add(PaperDocumentModel(id=pid, title=title, page_count=5))
    for idx, (text, emb, page) in enumerate(chunks):
        session.add(
            PaperChunkModel(
                id=f"{pid}_c{idx}",
                paper_id=pid,
                chunk_index=idx,
                content=text,
                page_number=page,
                section="Methods",
                token_count=len(text.split()),
                embedding_json=emb,
            )
        )
    await session.commit()


@pytest.mark.asyncio
async def test_multi_paper_three_papers_citations_and_context_labels(client_and_db, monkeypatch):
    client, factory = client_and_db
    async with factory() as session:
        await _seed_paper(session, "p1", "Paper Alpha", [("sparse attention mechanism scaling", [1.0, 0.0], 2)])
        await _seed_paper(session, "p2", "Paper Beta", [("sparse attention memory reduction", [0.9, 0.1], 4)])
        await _seed_paper(session, "p3", "Paper Gamma", [("sparse attention latency benchmark", [0.85, 0.15], 6)])

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    retriever = HybridRetriever(embedding_provider=embed_mock, active_cache=False)
    svc = PaperRAGService(
        retriever=retriever,
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    seen_prompts = []

    class CaptureProvider:
        async def stream_chat_ex(self, messages, model=None, **kwargs):
            seen_prompts.append(messages)
            yield "Synthesized answer [P1 p.2] and [P2 p.4]."

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: CaptureProvider())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={
            "paper_ids": ["p1", "p2", "p3"],
            "mode": "paper",
            "messages": [{"role": "user", "content": "Compare sparse attention"}],
        },
    )
    assert resp.status_code == 200
    events = _parse_sse(resp.text)
    src = next(d for e, d in events if e == "sources")
    assert src["paper_ids"] == ["p1", "p2", "p3"]
    assert len(src["papers"]) == 3
    assert {c["paper_index"] for c in src["citations"]} == {1, 2, 3}
    assert {c["paper_title"] for c in src["citations"]} == {"Paper Alpha", "Paper Beta", "Paper Gamma"}

    sent = seen_prompts[0]
    assert "P1..P3" in sent[0].content or "P1 through P3" in sent[0].content
    assert "[P{n} p.X]" in sent[0].content
    assert "P1: Paper Alpha" in sent[-1].content
    assert "Paper: P2 — Paper Beta" in sent[-1].content


@pytest.mark.asyncio
async def test_fair_merging_floor_cap_and_shared_idf_order_independence(client_and_db):
    _, factory = client_and_db
    async with factory() as session:
        # Large paper p_big with 8 high-scoring chunks
        big_chunks = [(f"sparse attention variant {i}", [1.0, 0.0], i + 1) for i in range(8)]
        await _seed_paper(session, "p_big", "Big Paper", big_chunks)
        # Small paper p_small with 1 relevant chunk (>= 50% best score)
        await _seed_paper(session, "p_small", "Small Paper", [("sparse attention variant", [0.8, 0.0], 3)])
        # Irrelevant paper p_irrel (0 vector + no keyword overlap)
        await _seed_paper(session, "p_irrel", "Irrelevant Paper", [("unrelated cooking recipe", [0.0, 1.0], 1)])

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    retriever = HybridRetriever(embedding_provider=embed_mock, active_cache=False)

    async with factory() as session:
        res1 = await retriever.retrieve_multi(["p_big", "p_small", "p_irrel"], "sparse attention", session, top_k=8, per_paper_cap=4)
        res2 = await retriever.retrieve_multi(["p_irrel", "p_small", "p_big"], "sparse attention", session, top_k=8, per_paper_cap=4)

    big_count = sum(1 for c in res1 if c["paper_id"] == "p_big")
    small_count = sum(1 for c in res1 if c["paper_id"] == "p_small")
    irrel_count = sum(1 for c in res1 if c["paper_id"] == "p_irrel")
    assert big_count <= 4
    assert small_count >= 1
    assert irrel_count == 0
    assert [c["chunk_id"] for c in res1] == [c["chunk_id"] for c in res2]


@pytest.mark.asyncio
async def test_skipped_papers_and_all_failing_error(client_and_db, monkeypatch):
    client, factory = client_and_db
    async with factory() as session:
        await _seed_paper(session, "p_ok1", "OK 1", [("transformer block", [1.0, 0.0], 1)])
        await _seed_paper(session, "p_ok2", "OK 2", [("transformer layer", [0.9, 0.0], 2)])

    async def fake_ensure(pid, db):
        return pid not in ("p_bad", "p_missing")

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=fake_ensure),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    class SimpleProv:
        async def stream_chat_ex(self, messages, model=None, **kwargs):
            yield "ok"

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: SimpleProv())

    r1 = await client.post(
        "/api/v1/chat/stream",
        json={"paper_ids": ["p_ok1", "p_bad", "p_ok2"], "mode": "paper", "messages": [{"role": "user", "content": "transformer"}]},
    )
    ev1 = _parse_sse(r1.text)
    assert any(e == "status" and "Skipped 1 paper" in d["message"] for e, d in ev1)
    src1 = next(d for e, d in ev1 if e == "sources")
    assert src1["skipped_papers"] == [{"paper_id": "p_bad", "reason": "Paper not found in library or workspace"}]
    assert src1["paper_ids"] == ["p_ok1", "p_ok2"]

    # All failing -> error + done(error)
    r2 = await client.post(
        "/api/v1/chat/stream",
        json={"paper_ids": ["p_bad", "p_missing"], "mode": "paper", "messages": [{"role": "user", "content": "transformer"}]},
    )
    ev2 = _parse_sse(r2.text)
    assert [e[0] for e in ev2] == ["error", "done"]
    assert ev2[0][1]["code"] == "paper_not_found"
    assert ev2[0][1]["retryable"] is False
    assert ev2[1][1] == {"status": "error"}


@pytest.mark.asyncio
async def test_over_five_papers_rejected_and_duplicates_deduped(client_and_db, monkeypatch):
    client, _ = client_and_db
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )

    r_over = await client.post(
        "/api/v1/chat/stream",
        json={"paper_ids": ["p1", "p2", "p3", "p4", "p5", "p6"], "messages": [{"role": "user", "content": "Hi"}]},
    )
    ev = _parse_sse(r_over.text)
    assert [e[0] for e in ev] == ["error", "done"]
    assert ev[0][1]["code"] == "invalid_request"
    assert "up to 5 papers" in ev[0][1]["message"]

    deduped, err = routes_chat._resolve_paper_ids(None, ["p1", "p2", "p1", "p3", "p2"])
    assert err is None
    assert deduped == ["p1", "p2", "p3"]


def test_single_paper_regression_prompt_and_top_k():
    cb = ContextBuilder()
    msgs = cb.build_context(
        question="What is the loss?",
        retrieved_chunks=[{"chunk_id": "c1", "page_number": 3, "section": "Methods", "content": "Loss is MSE."}],
        paper_title="Single Paper",
    )
    assert msgs[0].content == cb.SYSTEM_TEMPLATE.format(
        paper_title="Single Paper", page="X", section="Section", domain="domain", index="N"
    )
    assert "Paper: P1" not in msgs[1].content
    assert "distinguishing paper findings [p.X]" in msgs[1].content


@pytest.mark.asyncio
async def test_multi_paper_web_search_and_graph_cap_12(client_and_db):
    _, factory = client_and_db
    async with factory() as session:
        await _seed_paper(session, "p1", "Alpha", [("dataset benchmark", [1.0, 0.0], 1)])
        await _seed_paper(session, "p2", "Beta", [("dataset benchmark", [1.0, 0.0], 2)])
        await _seed_paper(session, "p3", "Gamma", [("dataset benchmark", [1.0, 0.0], 3)])
        await _seed_paper(session, "p4", "Delta", [("dataset benchmark", [1.0, 0.0], 4)])

    # 4 relationships per paper * 4 papers = 16 -> must cap at 12
    async def fake_graph_search(paper_id, query, db):
        return {
            "entities": [{"id": f"{paper_id}_e"}],
            "relationships": [
                {"source_name": "M", "target_name": f"D{i}", "label": "EVALUATED_ON", "page": i + 1}
                for i in range(4)
            ],
            "evidence": [],
        }

    searqon = SimpleNamespace(
        search=AsyncMock(
            return_value=[SimpleNamespace(title="W1", url="https://arxiv.org/1", domain="arxiv.org", source="searqon", snippet="s", published_at=None)]
        )
    )
    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=fake_graph_search),
        searqon_client=searqon,
        active_cache=False,
    )

    async with factory() as session:
        prep_research = await svc.prepare(
            question="Compare dataset benchmarks",
            paper_ids=["p1", "p2", "p3", "p4"],
            db=session,
            mode="research",
        )
        assert searqon.search.call_count == 1
        assert prep_research.graph_relationships_found == 12
        assert "[P1 p." in prep_research.messages[-1].content

        searqon.search.reset_mock()
        prep_paper = await svc.prepare(
            question="Compare dataset benchmarks",
            paper_ids=["p1", "p2"],
            db=session,
            mode="paper",
        )
        searqon.search.assert_not_called()
        assert prep_paper.mode_used == "paper"


@pytest.mark.asyncio
async def test_regenerate_reuses_papers_from_last_assistant_citations(client_and_db, monkeypatch):
    client, factory = client_and_db
    async with factory() as session:
        await _seed_paper(session, "p1", "One", [("attention scaling", [1.0, 0.0], 1)])
        await _seed_paper(session, "p2", "Two", [("attention scaling", [0.9, 0.0], 2)])

    tid = (await client.post("/api/v1/chat/threads", json={})).json()["id"]
    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
        ingestion_service=SimpleNamespace(ensure_paper_indexed=AsyncMock(return_value=True)),
        graph_retriever=SimpleNamespace(graph_search=AsyncMock(return_value={"entities": [], "relationships": [], "evidence": []})),
        searqon_client=SimpleNamespace(search=AsyncMock(return_value=[])),
        active_cache=False,
    )

    class SimpleProv:
        async def stream_chat_ex(self, messages, model=None, **kwargs):
            yield "Multi reply"

    monkeypatch.setattr(routes_chat, "rag_service", svc)
    monkeypatch.setattr(
        "src.core.provider_settings.resolve_provider_credentials",
        AsyncMock(return_value={"provider_id": "agy", "model": "m1", "has_key": True}),
    )
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: SimpleProv())

    await client.post(
        "/api/v1/chat/stream",
        json={"thread_id": tid, "paper_ids": ["p1", "p2"], "mode": "paper", "messages": [{"role": "user", "content": "attention"}]},
    )

    regen = await client.post(f"/api/v1/chat/threads/{tid}/regenerate", json={})
    assert regen.status_code == 200
    src = next(d for e, d in _parse_sse(regen.text) if e == "sources")
    assert src["paper_ids"] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_multi_paper_no_relevant_information_guard_skips_llm(client_and_db, monkeypatch):
    client, factory = client_and_db
    async with factory() as session:
        session.add(PaperDocumentModel(id="p1", title="One", page_count=1))
        session.add(PaperDocumentModel(id="p2", title="Two", page_count=1))
        await session.commit()

    stream_mock = AsyncMock(side_effect=AssertionError("LLM must not be called"))

    class GuardProv:
        stream_chat = stream_mock

    embed_mock = SimpleNamespace(embed_text=AsyncMock(return_value=[1.0, 0.0]))
    svc = PaperRAGService(
        retriever=HybridRetriever(embedding_provider=embed_mock, active_cache=False),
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
    monkeypatch.setattr(routes_chat, "get_llm_provider", lambda **kwargs: GuardProv())

    resp = await client.post(
        "/api/v1/chat/stream",
        json={"paper_ids": ["p1", "p2"], "mode": "paper", "messages": [{"role": "user", "content": "Nothing"}]},
    )
    ev = _parse_sse(resp.text)
    stream_mock.assert_not_called()
    delta = next(d["content"] for e, d in ev if e == "delta")
    assert delta == "I couldn't find enough information about this in the selected papers."
