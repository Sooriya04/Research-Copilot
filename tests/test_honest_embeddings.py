"""Tests for Task I2: honest embeddings, migration, lexical degradation, re-embed job, and status endpoints."""

import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.routes_paper_rag import router as paper_rag_router
from src.core.database import Base, get_db, migrate_sqlite_columns
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.embeddings import (
    BREAKER_FAILURE_THRESHOLD,
    BREAKER_OPEN_SECONDS,
    EmbeddingUnavailable,
    EmbedderHealth,
    OllamaEmbeddingProvider,
)
from src.rag.ingestion import DocumentChunk, PaperIngestionService
from src.rag.reembed import (
    get_reembed_stats,
    is_in_cooldown,
    queue_stale_reembeds,
    reembed_paper,
    reset_reembed_state,
)
from src.rag.retriever import HybridRetriever, RetrievalResult, cosine_similarity


def _make_memory_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def test_no_fallback_embedding_exists():
    import src.rag.embeddings as emb_mod

    assert not hasattr(emb_mod, "_fallback_embedding")
    with open(emb_mod.__file__, "r", encoding="utf-8") as f:
        src = f.read()
    assert "sha256" not in src.lower()
    assert "hashlib" not in src.lower()


def test_cosine_similarity_raises_on_dim_mismatch():
    with pytest.raises(ValueError, match="mismatch"):
        cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0])


@pytest.mark.asyncio
async def test_ollama_embed_batch_and_truncation():
    seen_payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/embed"
        body = json.loads(request.content.decode())
        seen_payloads.append(body)
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3] for _ in body["input"]]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OllamaEmbeddingProvider(base_url="http://ollama.test", model="nomic-embed-text", batch_size=16, client=client)
    texts = ["a" * 5000 if i == 0 else f"chunk {i}" for i in range(20)]
    vecs = await provider.embed_batch(texts)
    assert len(vecs) == 20
    assert provider.dim == 3
    assert len(seen_payloads) == 2
    assert len(seen_payloads[0]["input"]) == 16
    assert len(seen_payloads[1]["input"]) == 4
    assert len(seen_payloads[0]["input"][0]) == 4000
    await client.aclose()


@pytest.mark.asyncio
async def test_ollama_404_fallback_to_legacy_embeddings():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/embed":
            return httpx.Response(404, text="404 page not found")
        return httpx.Response(200, json={"embedding": [1.0, 2.0, 3.0, 4.0]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OllamaEmbeddingProvider(base_url="http://ollama.test", model="nomic-embed-text", client=client)
    vecs = await provider.embed_batch(["one", "two", "three"])
    assert len(vecs) == 3
    assert provider.dim == 4
    assert paths.count("/api/embed") == 1
    assert paths.count("/api/embeddings") == 3
    await client.aclose()


@pytest.mark.asyncio
async def test_ollama_error_classification_and_all_or_nothing_batch():
    def model_missing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text='{"error":"model \'nomic-embed-text\' not found, try pulling it first"}')

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(model_missing_handler))
    p1 = OllamaEmbeddingProvider(base_url="http://ollama.test", model="nomic-embed-text", client=c1)
    with pytest.raises(EmbeddingUnavailable) as exc_info:
        await p1.embed_text("hi")
    assert exc_info.value.reason == "model_missing"
    assert "ollama pull nomic-embed-text" in exc_info.value.message
    await c1.aclose()

    calls = {"n": 0}

    def fail_second_batch(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content.decode())
        if calls["n"] == 1:
            return httpx.Response(200, json={"embeddings": [[1.0, 2.0] for _ in body["input"]]})
        return httpx.Response(500, text="boom")

    c2 = httpx.AsyncClient(transport=httpx.MockTransport(fail_second_batch))
    p2 = OllamaEmbeddingProvider(base_url="http://ollama.test", model="nomic-embed-text", batch_size=2, client=c2)
    with pytest.raises(EmbeddingUnavailable) as exc2:
        await p2.embed_batch(["a", "b", "c"])
    assert exc2.value.reason == "bad_response"
    await c2.aclose()


@pytest.mark.asyncio
async def test_ollama_circuit_breaker_opens_and_recovers():
    calls = {"n": 0}
    mode = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if mode["fail"]:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"embeddings": [[0.5, 0.5]]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OllamaEmbeddingProvider(base_url="http://ollama.test", model="nomic-embed-text", client=client)

    for _ in range(BREAKER_FAILURE_THRESHOLD):
        with pytest.raises(EmbeddingUnavailable) as e:
            await provider.embed_text("x")
        assert e.value.reason == "unreachable"

    assert calls["n"] == BREAKER_FAILURE_THRESHOLD
    # Breaker is open: fails fast without HTTP calls
    with pytest.raises(EmbeddingUnavailable):
        await provider.embed_text("x")
    assert calls["n"] == BREAKER_FAILURE_THRESHOLD

    # Simulate breaker timeout elapsed and Ollama coming back up
    provider._breaker_open_until = time.monotonic() - 1.0
    mode["fail"] = False
    vec = await provider.embed_text("x")
    assert vec == [0.5, 0.5]
    assert provider._consecutive_failures == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_ollama_dim_mismatch_and_timeout():
    def bad_dim(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2], [0.1, 0.2, 0.3]]})

    c1 = httpx.AsyncClient(transport=httpx.MockTransport(bad_dim))
    p1 = OllamaEmbeddingProvider(base_url="http://ollama.test", model="m", client=c1)
    with pytest.raises(EmbeddingUnavailable) as e1:
        await p1.embed_batch(["a", "b"])
    assert e1.value.reason == "bad_response"
    await c1.aclose()

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    c2 = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
    p2 = OllamaEmbeddingProvider(base_url="http://ollama.test", model="m", client=c2)
    with pytest.raises(EmbeddingUnavailable) as e2:
        await p2.embed_text("a")
    assert e2.value.reason == "timeout"
    await c2.aclose()


def test_sqlite_migration_tags_legacy_vectors():
    eng = create_engine("sqlite:///:memory:")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE papers (id TEXT PRIMARY KEY, title TEXT)"))
        conn.execute(text("CREATE TABLE chunks (id TEXT PRIMARY KEY, paper_id TEXT, embedding_json TEXT)"))
        conn.execute(text("INSERT INTO papers (id, title) VALUES ('p1', 'Old Paper')"))
        conn.execute(text("INSERT INTO chunks (id, paper_id, embedding_json) VALUES ('c1', 'p1', '[0.1, 0.2, 0.3]')"))
        conn.execute(text("INSERT INTO papers (id, title) VALUES ('p2', 'Empty Paper')"))

        migrate_sqlite_columns(conn)

        row = conn.execute(text("SELECT embedding_model, embedding_dim FROM chunks WHERE id='c1'")).fetchone()
        assert row == ("legacy-unverified", 3)
        p1_state = conn.execute(text("SELECT embedding_state FROM papers WHERE id='p1'")).scalar()
        assert p1_state == "lexical_only"
        p2_state = conn.execute(text("SELECT embedding_state FROM papers WHERE id='p2'")).scalar()
        assert p2_state is None
    eng.dispose()


@pytest.mark.asyncio
async def test_ingest_chunks_honest_full_and_lexical_only():
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    chunks = [
        DocumentChunk(chunk_id="p1_c0", paper_id="p1", chunk_index=0, content="Transformers use attention.", page_number=1, section="Intro", token_count=3)
    ]

    down_provider = MagicMock()
    down_provider.model = "nomic-embed-text"
    down_provider.embed_batch = AsyncMock(side_effect=EmbeddingUnavailable("unreachable", "Ollama down"))
    svc_down = PaperIngestionService(embedding_provider=down_provider)

    async with factory() as db:
        doc = await svc_down.ingest_chunks("p1", "Paper 1", chunks, db=db)
        assert doc.embedding_state == "lexical_only"
        assert doc.embedding_model is None
        c = (await db.execute(select(PaperChunkModel).where(PaperChunkModel.id == "p1_c0"))).scalar_one()
        assert c.embedding_json is None
        assert c.embedding_model is None
        assert c.embedding_dim is None

    up_provider = MagicMock()
    up_provider.model = "nomic-embed-text"
    up_provider.embed_batch = AsyncMock(return_value=[[0.2, 0.4, 0.6]])
    svc_up = PaperIngestionService(embedding_provider=up_provider)

    async with factory() as db:
        doc = await svc_up.ingest_chunks("p1", "Paper 1", chunks, db=db)
        assert doc.embedding_state == "full"
        assert doc.embedding_model == "nomic-embed-text"
        assert doc.embedding_updated_at is not None
        c = (await db.execute(select(PaperChunkModel).where(PaperChunkModel.id == "p1_c0"))).scalar_one()
        assert c.embedding_json == [0.2, 0.4, 0.6]
        assert c.embedding_model == "nomic-embed-text"
        assert c.embedding_dim == 3

    await engine.dispose()


@pytest.mark.asyncio
async def test_retriever_degrades_honestly_and_ignores_legacy_vectors(caplog):
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_ok", title="OK", embedding_state="full", embedding_model="nomic-embed-text"))
        db.add(PaperDocumentModel(id="p_leg", title="Legacy", embedding_state="lexical_only"))
        db.add(PaperDocumentModel(id="p_dim", title="BadDim", embedding_state="lexical_only"))
        db.add(PaperChunkModel(id="p_ok_c0", paper_id="p_ok", chunk_index=0, content="attention mechanism transformer", page_number=1, section="Intro", token_count=3, embedding_json=[1.0, 0.0], embedding_model="nomic-embed-text", embedding_dim=2))
        db.add(PaperChunkModel(id="p_leg_c0", paper_id="p_leg", chunk_index=0, content="attention mechanism legacy", page_number=1, section="Intro", token_count=3, embedding_json=[1.0, 0.0], embedding_model="legacy-unverified", embedding_dim=2))
        db.add(PaperChunkModel(id="p_dim_c0", paper_id="p_dim", chunk_index=0, content="attention mechanism mismatch", page_number=1, section="Intro", token_count=3, embedding_json=[1.0, 0.0, 0.0], embedding_model="nomic-embed-text", embedding_dim=3))
        await db.commit()

    fake_cache = MagicMock()
    fake_cache.get_chunks = AsyncMock(return_value=None)

    # 1. Embedder healthy + matching paper -> hybrid
    up = MagicMock()
    up.model = "nomic-embed-text"
    up.health = AsyncMock(return_value=EmbedderHealth(True, "nomic-embed-text", 2, None, "now"))
    up.embed_text = AsyncMock(return_value=[1.0, 0.0])
    r_up = HybridRetriever(embedding_provider=up, active_cache=fake_cache)

    async with factory() as db:
        res_ok = await r_up.retrieve("p_ok", "attention", db)
        assert isinstance(res_ok, RetrievalResult)
        assert res_ok.retrieval_mode == "hybrid"
        assert res_ok.lexical_reason is None
        assert res_ok[0]["vector_score"] > 0

        # 2. Legacy-unverified vectors NEVER scored -> lexical
        res_leg = await r_up.retrieve("p_leg", "attention", db)
        assert res_leg.retrieval_mode == "lexical"
        assert res_leg.lexical_reason == "papers_not_embedded"
        assert res_leg[0]["vector_score"] == 0.0

        # 3. Wrong dim -> lexical + model_mismatch + warning logged
        caplog.clear()
        res_dim = await r_up.retrieve("p_dim", "attention", db)
        assert res_dim.retrieval_mode == "lexical"
        assert res_dim.lexical_reason == "model_mismatch"
        assert res_dim[0]["vector_score"] == 0.0

        # 4. Multi-paper: one embedded + one legacy -> WHOLE request lexical
        res_multi = await r_up.retrieve_multi(["p_ok", "p_leg"], "attention", db)
        assert res_multi.retrieval_mode == "lexical"
        assert all(item["vector_score"] == 0.0 for item in res_multi)

        # 5. Multi-paper with embedder down -> lexical + embedder_unavailable
        down = MagicMock()
        down.model = "nomic-embed-text"
        down.health = AsyncMock(return_value=EmbedderHealth(False, "nomic-embed-text", None, {"reason": "unreachable", "message": "down"}, "now"))
        r_down = HybridRetriever(embedding_provider=down, active_cache=fake_cache)
        res_down = await r_down.retrieve("p_ok", "attention", db)
        assert res_down.retrieval_mode == "lexical"
        assert res_down.lexical_reason == "embedder_unavailable"

        # 6. Model missing -> lexical + model_missing
        miss = MagicMock()
        miss.model = "nomic-embed-text"
        miss.health = AsyncMock(return_value=EmbedderHealth(False, "nomic-embed-text", None, {"reason": "model_missing", "message": "missing"}, "now"))
        r_miss = HybridRetriever(embedding_provider=miss, active_cache=fake_cache)
        res_miss = await r_miss.retrieve("p_ok", "attention", db)
        assert res_miss.retrieval_mode == "lexical"
        assert res_miss.lexical_reason == "model_missing"

    await engine.dispose()


@pytest.mark.asyncio
async def test_reembed_job_failure_cooldown_and_success():
    reset_reembed_state()
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_re", title="Reembed Me", embedding_state="lexical_only"))
        db.add(PaperChunkModel(id="p_re_c0", paper_id="p_re", chunk_index=0, content="hello", page_number=1, section="S", token_count=1, embedding_json=[9.0], embedding_model="legacy-unverified", embedding_dim=1))
        await db.commit()

    bad = MagicMock()
    bad.model = "nomic-embed-text"
    bad.embed_batch = AsyncMock(side_effect=EmbeddingUnavailable("unreachable", "offline"))
    res_fail = await reembed_paper("p_re", session_factory=factory, embedding_provider=bad)
    assert res_fail["status"] == "failed"
    assert is_in_cooldown("p_re")

    # DB rows untouched after failure
    async with factory() as db:
        c = (await db.execute(select(PaperChunkModel).where(PaperChunkModel.id == "p_re_c0"))).scalar_one()
        assert c.embedding_model == "legacy-unverified"
        assert c.embedding_json == [9.0]

    # Cooldown prevents immediate retry when respect_cooldown=True
    res_cd = await reembed_paper("p_re", session_factory=factory, embedding_provider=bad)
    assert res_cd["status"] == "cooldown"

    good = MagicMock()
    good.model = "nomic-embed-text"
    good.embed_batch = AsyncMock(return_value=[[0.3, 0.4]])
    with patch("src.rag.active_cache.get_active_paper_cache") as mock_cache_fn:
        cache_obj = MagicMock()
        cache_obj.invalidate_paper = AsyncMock(return_value=True)
        mock_cache_fn.return_value = cache_obj
        res_ok = await reembed_paper("p_re", session_factory=factory, embedding_provider=good, respect_cooldown=False)
        assert res_ok["status"] == "ok"
        cache_obj.invalidate_paper.assert_awaited_once_with("p_re")

    async with factory() as db:
        doc = (await db.execute(select(PaperDocumentModel).where(PaperDocumentModel.id == "p_re"))).scalar_one()
        assert doc.embedding_state == "full"
        assert doc.embedding_model == "nomic-embed-text"
        c = (await db.execute(select(PaperChunkModel).where(PaperChunkModel.id == "p_re_c0"))).scalar_one()
        assert c.embedding_json == [0.3, 0.4]
        assert c.embedding_model == "nomic-embed-text"
        assert c.embedding_dim == 2

    stats = get_reembed_stats()
    assert stats["done"] >= 1
    assert stats["failed"] >= 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_embedding_status_and_reembed_endpoints():
    reset_reembed_state()
    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p1", title="P1", embedding_state="lexical_only"))
        db.add(PaperChunkModel(id="p1_c0", paper_id="p1", chunk_index=0, content="txt", page_number=1, section="S", token_count=1, embedding_json=[0.1, 0.2], embedding_model="legacy-unverified", embedding_dim=2))
        await db.commit()

    app = FastAPI()
    app.include_router(paper_rag_router)

    async def _override_db():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    down_prov = MagicMock()
    down_prov.model = "nomic-embed-text"
    down_prov.health = AsyncMock(
        return_value=EmbedderHealth(
            False,
            "nomic-embed-text",
            None,
            {"reason": "unreachable", "message": "Embedding server unreachable at http://localhost:11434"},
            "2026-12-22T14:00:00+00:00",
        )
    )

    up_prov = MagicMock()
    up_prov.model = "nomic-embed-text"
    up_prov.health = AsyncMock(
        return_value=EmbedderHealth(True, "nomic-embed-text", 768, None, "2026-12-22T14:01:00+00:00")
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        with patch("src.rag.embeddings.get_embedding_provider", return_value=down_prov):
            r_down = await ac.get("/api/v1/rag/embedding-status")
            assert r_down.status_code == 200
            d_down = r_down.json()
            assert d_down["embedder"]["available"] is False
            assert d_down["papers"]["lexical_only"] == 1
            assert d_down["chunks"]["legacy_unverified"] == 1

            r_503 = await ac.post("/api/v1/papers/p1/reembed")
            assert r_503.status_code == 503
            assert r_503.json()["error"]["code"] == "provider_unavailable"

            r_bulk_503 = await ac.post("/api/v1/rag/reembed", json={"scope": "stale"})
            assert r_bulk_503.status_code == 503

        with patch("src.rag.embeddings.get_embedding_provider", return_value=up_prov), \
             patch("src.rag.reembed.schedule_reembed_paper", return_value=True), \
             patch("src.rag.reembed.queue_stale_reembeds", new=AsyncMock(return_value=1)):
            r_up = await ac.get("/api/v1/rag/embedding-status")
            assert r_up.status_code == 200
            assert r_up.json()["embedder"]["available"] is True

            r_404 = await ac.post("/api/v1/papers/missing-id/reembed")
            assert r_404.status_code == 404

            r_202 = await ac.post("/api/v1/papers/p1/reembed")
            assert r_202.status_code == 202
            assert r_202.json()["queued"] is True

            r_bulk = await ac.post("/api/v1/rag/reembed", json={"scope": "stale"})
            assert r_bulk.status_code == 200
            assert r_bulk.json()["queued"] == 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_rag_service_emits_lexical_status_and_omits_for_abstract_only():
    from src.papers.identity import ResolvedPaper
    from src.rag.service import PaperRAGService

    engine, factory = _make_memory_db()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_lex", title="Lexical Paper", embedding_state="lexical_only"))
        db.add(PaperChunkModel(id="p_lex_c0", paper_id="p_lex", chunk_index=0, content="transformer attention mechanism", page_number=1, section="Intro", token_count=3, embedding_json=None))
        await db.commit()

    down_prov = MagicMock()
    down_prov.model = "nomic-embed-text"
    down_prov.health = AsyncMock(
        return_value=EmbedderHealth(False, "nomic-embed-text", None, {"reason": "unreachable", "message": "down"}, "now")
    )
    fake_cache = MagicMock()
    fake_cache.is_cached = AsyncMock(return_value=True)
    fake_cache.get_chunks = AsyncMock(return_value=None)
    fake_cache.get_paper = AsyncMock(return_value={"title": "Lexical Paper"})

    statuses = []

    async def on_status(stage, msg):
        statuses.append((stage, msg))

    retriever = HybridRetriever(embedding_provider=down_prov, active_cache=fake_cache)
    svc = PaperRAGService(retriever=retriever, active_cache=fake_cache)
    svc.ingestion.ensure_paper_indexed = AsyncMock(return_value=True)
    svc.query_router.route_query = MagicMock(return_value="hybrid")
    svc.query_router.decide_external_search = MagicMock(return_value=(False, "mode: paper"))

    async with factory() as db:
        prep = await svc.prepare("attention", paper_id="p_lex", db=db, mode="paper", on_status=on_status)
        assert prep.retrieval_mode == "lexical"
        assert prep.lexical_reason == "embedder_unavailable"
        assert any("keyword search" in m for _, m in statuses)

    # Abstract-only skips retrieval -> retrieval_mode stays None
    abs_resolved = ResolvedPaper(
        canonical_id="abs-1",
        requested_id="abs-1",
        title="Abstract Only",
        abstract="This paper studies efficient attention mechanisms in detail for long contexts.",
        state="abstract_only",
        source="library",
    )
    with patch("src.rag.service.resolve_paper", new=AsyncMock(return_value=abs_resolved)):
        async with factory() as db:
            prep_abs = await svc.prepare("attention", paper_id="abs-1", db=db, mode="paper")
            assert prep_abs.retrieval_mode is None
            assert prep_abs.lexical_reason is None

    await engine.dispose()

