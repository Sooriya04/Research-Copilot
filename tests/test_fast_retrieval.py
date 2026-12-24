"""Comprehensive tests for Task I4: binary vecstore, PaperIndex cache, equivalence vs reference, Redis recovery, backfill, warm-up, and performance."""

import asyncio
import json
import random
import statistics
import time
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.routes_paper_rag import router as paper_rag_router
from src.core.config import settings
from src.core.database import Base
from src.core.models import PaperChunkModel, PaperDocumentModel, WorkspacePaperModel
from src.rag.active_cache import ActivePaperCache
from src.rag.embeddings import EmbedderHealth
from src.rag.index_cache import PaperIndexCache, fetch_paper_version, version_hash
from src.rag.ingestion import DocumentChunk, PaperIngestionService
from src.rag.redis_client import RecoveringRedisClient
from src.rag.retriever import BM25Ranker, HybridRetriever, cosine_similarity
from src.rag.vecstore import backfill_blobs, blob_to_vec, vec_to_blob
from src.rag.warmup import WorkspaceWarmupManager


def _make_file_db(tmp_path, name="test.db"):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


class _FakeBinaryRedis:
    """Minimal in-memory binary/text Redis stub supporting get/set/delete/scan_iter/ping."""

    def __init__(self):
        self.store = {}
        self.fail = False
        self.calls = 0

    async def ping(self):
        self.calls += 1
        if self.fail:
            raise ConnectionError("redis down")
        return True

    async def get(self, key):
        self.calls += 1
        if self.fail:
            raise ConnectionError("redis down")
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.calls += 1
        if self.fail:
            raise ConnectionError("redis down")
        self.store[key] = value
        return True

    async def delete(self, *keys):
        self.calls += 1
        if self.fail:
            raise ConnectionError("redis down")
        for k in keys:
            self.store.pop(k, None)
        return len(keys)

    async def scan_iter(self, match="*"):
        import fnmatch
        self.calls += 1
        if self.fail:
            raise ConnectionError("redis down")
        for k in list(self.store.keys()):
            ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
            if fnmatch.fnmatch(ks, match):
                yield k

    def pipeline(self):
        return _FakePipeline(self)


class _FakePipeline:
    def __init__(self, redis_stub):
        self._r = redis_stub
        self._ops = []

    def get(self, key):
        self._ops.append(("get", key, None, None))
        return self

    def set(self, key, value, ex=None):
        self._ops.append(("set", key, value, ex))
        return self

    async def execute(self):
        res = []
        for op, key, value, ex in self._ops:
            if op == "get":
                res.append(await self._r.get(key))
            else:
                res.append(await self._r.set(key, value, ex=ex))
        self._ops.clear()
        return res


def test_vecstore_blob_roundtrip_and_validation():
    vec = [0.1, -0.25, 3.5, 0.0]
    blob = vec_to_blob(vec)
    assert isinstance(blob, bytes)
    assert len(blob) == 16  # 4 * 4 bytes little-endian float32
    arr = blob_to_vec(blob, 4)
    assert arr.dtype == np.float32
    assert np.allclose(arr, np.asarray(vec, dtype=np.float32), atol=1e-6)

    with pytest.raises(ValueError, match="length"):
        blob_to_vec(blob, 5)
    with pytest.raises(ValueError):
        blob_to_vec("not-bytes", 4)  # type: ignore

    # Normalized vs unnormalized cosine equivalence
    q = [1.5, 2.0, -0.5, 0.8]
    ref = cosine_similarity(vec, q)
    v_n = arr / np.linalg.norm(arr)
    q_n = np.asarray(q, dtype=np.float32)
    q_n = q_n / np.linalg.norm(q_n)
    assert abs(float(v_n @ q_n) - ref) < 1e-5


@pytest.mark.asyncio
async def test_equivalence_single_multi_and_lexical(tmp_path):
    engine, factory = _make_file_db(tmp_path, "eq.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    rng = random.Random(123)
    dim = 32
    vocab = ["alpha", "beta", "gamma", "delta", "attention", "transformer", "cache", "matrix", "paper", "metric"]
    model = "nomic-embed-text"

    def rvec():
        return [rng.uniform(-1.0, 1.0) for _ in range(dim)]

    def rtext(i):
        return f"Chunk {i}: " + " ".join(rng.choice(vocab) for _ in range(12))

    async with factory() as db:
        for pid, n_chunks, legacy in (("p1", 12, False), ("p2", 8, False), ("p3", 6, False), ("p_leg", 5, True)):
            db.add(PaperDocumentModel(id=pid, title=pid, embedding_state="lexical_only" if legacy else "full", embedding_model=None if legacy else model))
            for i in range(n_chunks):
                v = rvec()
                db.add(PaperChunkModel(
                    id=f"{pid}_c{i}",
                    paper_id=pid,
                    chunk_index=i,
                    content=rtext(i),
                    page_number=i + 1,
                    section="Body",
                    token_count=12,
                    embedding_json=v,
                    embedding_blob=None if legacy else vec_to_blob(v),
                    embedding_model="legacy-unverified" if legacy else model,
                    embedding_dim=dim,
                ))
        await db.commit()

    q_vec = rvec()
    query = "attention transformer matrix"
    emb_up = MagicMock(model=model, health=AsyncMock(return_value=EmbedderHealth(True, model, dim, None, "now")), embed_text=AsyncMock(return_value=q_vec))
    ret = HybridRetriever(embedding_provider=emb_up, active_cache=False, index_cache=PaperIndexCache())

    async with factory() as db:
        # Single paper hybrid
        fast_1 = await ret.retrieve("p1", query, db, top_k=5)
        ref_1 = await ret.retrieve_reference("p1", query, db, top_k=5)
        assert fast_1.retrieval_mode == ref_1.retrieval_mode == "hybrid"
        assert [c["chunk_id"] for c in fast_1] == [c["chunk_id"] for c in ref_1]
        for a, b in zip(fast_1, ref_1):
            assert abs(a["score"] - b["score"]) <= 1e-4

        # Multi-paper unequal sizes hybrid + order independence
        fast_m1 = await ret.retrieve_multi(["p1", "p2", "p3"], query, db, top_k=8, per_paper_cap=4)
        fast_m2 = await ret.retrieve_multi(["p3", "p1", "p2"], query, db, top_k=8, per_paper_cap=4)
        ref_m = await ret.retrieve_multi_reference(["p1", "p2", "p3"], query, db, top_k=8, per_paper_cap=4)
        assert [c["chunk_id"] for c in fast_m1] == [c["chunk_id"] for c in ref_m]
        assert [c["chunk_id"] for c in fast_m2] == [c["chunk_id"] for c in ref_m]
        for a, b in zip(fast_m1, ref_m):
            assert abs(a["score"] - b["score"]) <= 1e-4

        # Mixed with legacy-unverified paper -> whole request lexical matching reference
        fast_lex = await ret.retrieve_multi(["p1", "p_leg"], query, db, top_k=8)
        ref_lex = await ret.retrieve_multi_reference(["p1", "p_leg"], query, db, top_k=8)
        assert fast_lex.retrieval_mode == ref_lex.retrieval_mode == "lexical"
        assert [c["chunk_id"] for c in fast_lex] == [c["chunk_id"] for c in ref_lex]
        for a, b in zip(fast_lex, ref_lex):
            assert abs(a["score"] - b["score"]) <= 1e-4

    await engine.dispose()


def test_shared_idf_bm25_matches_concatenated_corpus():
    from collections import Counter
    bm25 = BM25Ranker()
    docs_a = ["transformer attention mechanism", "matrix multiply fast kernel"]
    docs_b = ["attention scaling quantization", "benchmark latency metric attention"]
    query = "attention matrix"

    direct = bm25.score_corpus(query, docs_a + docs_b)

    all_docs = docs_a + docs_b
    tfs = [Counter(bm25.tokenize(d)) for d in all_docs]
    lens = [sum(tf.values()) for tf in tfs]
    df_a, df_b = {}, {}
    for tf in tfs[:2]:
        for t in tf:
            df_a[t] = df_a.get(t, 0) + 1
    for tf in tfs[2:]:
        for t in tf:
            df_b[t] = df_b.get(t, 0) + 1
    q_tokens = bm25.tokenize(query)
    df_union = {qt: df_a.get(qt, 0) + df_b.get(qt, 0) for qt in set(q_tokens)}
    precomp = bm25.score_precomputed(q_tokens, tfs, lens, df_union, len(all_docs), sum(lens) / len(all_docs))

    for a, b in zip(direct, precomp):
        assert abs(a - b) < 1e-9


@pytest.mark.asyncio
async def test_index_cache_concurrency_version_lru_and_refcount(tmp_path):
    engine, factory = _make_file_db(tmp_path, "lru.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        for pid in ("p1", "p2"):
            db.add(PaperDocumentModel(id=pid, title=pid, embedding_state="full", embedding_model="m"))
            db.add(PaperChunkModel(id=f"{pid}_c0", paper_id=pid, chunk_index=0, content="hello world", page_number=1, section="S", token_count=2, embedding_blob=vec_to_blob([1.0, 0.0]), embedding_model="m", embedding_dim=2))
        await db.commit()

    cache = PaperIndexCache(max_bytes=1024 * 1024)

    async def _get_one():
        async with factory() as db:
            return await cache.get_or_build("p1", db, provider_model="m")

    # 10 concurrent queries -> 1 build (1 miss, 9 hits)
    results = await asyncio.gather(*(_get_one() for _ in range(10)))
    assert len({id(r) for r in results}) == 1
    assert cache.misses == 1
    assert cache.hits == 9

    # Version change triggers rebuild
    async with factory() as db:
        doc = await db.get(PaperDocumentModel, "p1")
        doc.embedding_state = "partial"
        await db.commit()
    async with factory() as db:
        rebuilt = await cache.get_or_build("p1", db, provider_model="m")
    assert rebuilt is not results[0]

    # Refcount prevents eviction of in-use index
    tiny = PaperIndexCache(max_bytes=1)
    async with factory() as db:
        async with tiny.acquire("p1", db, provider_model="m"):
            await tiny.get_or_build("p2", db, provider_model="m")
            assert "p1" in tiny._entries  # pinned!
    assert "p1" not in tiny._entries  # evicted after release
    assert tiny.stats()["evictions"] >= 1

    await engine.dispose()


@pytest.mark.asyncio
async def test_backfill_and_dual_write(tmp_path, monkeypatch):
    engine, factory = _make_file_db(tmp_path, "bf.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p_bf", title="BF", embedding_state="full", embedding_model="m"))
        db.add(PaperChunkModel(id="c_real", paper_id="p_bf", chunk_index=0, content="real", page_number=1, section="S", token_count=1, embedding_json=[0.5, 0.5], embedding_blob=None, embedding_model="m", embedding_dim=2))
        db.add(PaperChunkModel(id="c_leg", paper_id="p_bf", chunk_index=1, content="leg", page_number=1, section="S", token_count=1, embedding_json=[0.1, 0.2], embedding_blob=None, embedding_model="legacy-unverified", embedding_dim=2))
        await db.commit()

    r1 = await backfill_blobs(session_factory=factory, batch=1)
    assert r1 == {"converted": 1, "remaining": 0}
    r2 = await backfill_blobs(session_factory=factory, batch=1)
    assert r2 == {"converted": 0, "remaining": 0}  # idempotent

    async with factory() as db:
        c_real = await db.get(PaperChunkModel, "c_real")
        c_leg = await db.get(PaperChunkModel, "c_leg")
        assert c_real.embedding_blob == vec_to_blob([0.5, 0.5])
        assert c_leg.embedding_blob is None  # legacy-unverified skipped

    # Dual-write with embedding_store_json=False writes blob only
    monkeypatch.setattr(settings, "embedding_store_json", False)
    emb = MagicMock(model="m", embed_batch=AsyncMock(return_value=[[0.2, 0.8]]))
    svc = PaperIngestionService(embedding_provider=emb, paper_drift_client=None)
    async with factory() as db:
        await svc.ingest_chunks("p_nojson", "NoJSON", [DocumentChunk(chunk_id="nj_0", paper_id="p_nojson", chunk_index=0, content="hi", page_number=1, section="S", token_count=1)], db=db)
        c_nj = await db.get(PaperChunkModel, "nj_0")
        assert c_nj.embedding_blob == vec_to_blob([0.2, 0.8])
        assert c_nj.embedding_json is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_redis_binary_cache_and_recovering_breaker(tmp_path):
    engine, factory = _make_file_db(tmp_path, "redis.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="pr", title="PR", embedding_state="full", embedding_model="m"))
        db.add(PaperChunkModel(id="pr_c0", paper_id="pr", chunk_index=0, content="binary cache test", page_number=1, section="S", token_count=3, embedding_json=[1.0, 0.0], embedding_blob=vec_to_blob([1.0, 0.0]), embedding_model="m", embedding_dim=2))
        await db.commit()

    fake_text = _FakeBinaryRedis()
    fake_bin = _FakeBinaryRedis()
    # Share backing store just like a single Redis server with text + binary connections
    fake_bin.store = fake_text.store
    cache = ActivePaperCache(redis_client=fake_text, binary_redis_client=fake_bin, enabled=True)

    async with factory() as db:
        await cache.load_paper("pr", db)
        # Text chunk cache no longer stores embedding_json
        txt_chunks = await cache.get_chunks("pr")
        assert "embedding_json" not in txt_chunks[0]

        idx_cache = PaperIndexCache()
        idx1 = await idx_cache.get_or_build("pr", db, provider_model="m", active_cache=cache)
        assert idx1.source == "sqlite"
        idx_cache.invalidate("pr")
        idx2 = await idx_cache.get_or_build("pr", db, provider_model="m", active_cache=cache)
        assert idx2.source == "redis"
        assert np.allclose(idx1.matrix, idx2.matrix)

        # Invalidation deletes binary keys
        await cache.invalidate_paper("pr")
        assert not any(":emb:" in str(k) for k in fake_bin.store.keys())

    # Circuit breaker opens, fails fast, and recovers (never permanent)
    t_now = [0.0]
    mgr = RecoveringRedisClient(url="redis://127.0.0.1:1", breaker_open_seconds=10.0, clock=lambda: t_now[0])
    mgr.record_failure("boom")
    assert mgr.get_status()["breaker"] == "open"
    assert mgr._allow_attempt() is False
    t_now[0] = 11.0
    assert mgr.get_status()["breaker"] == "half_open"
    assert mgr._allow_attempt() is True
    mgr.record_success()
    assert mgr.get_status()["breaker"] == "closed"

    await engine.dispose()


@pytest.mark.asyncio
async def test_workspace_warmup_and_cache_status_endpoints(tmp_path):
    engine, factory = _make_file_db(tmp_path, "warm.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="w1", title="W1", embedding_state="full", embedding_model="m"))
        db.add(PaperChunkModel(id="w1_c0", paper_id="w1", chunk_index=0, content="warm text", page_number=1, section="S", token_count=2, embedding_blob=vec_to_blob([1.0, 0.0]), embedding_model="m", embedding_dim=2))
        db.add(WorkspacePaperModel(workspace_id="ws-a", paper_id="w1"))
        db.add(WorkspacePaperModel(workspace_id="ws-a", paper_id="w_missing"))
        await db.commit()

    idx_cache = PaperIndexCache()
    mgr = WorkspaceWarmupManager(session_factory=factory, index_cache=idx_cache, active_cache=ActivePaperCache(enabled=False))
    res = await mgr.activate("ws-a")
    assert res["workspace_id"] == "ws-a"
    assert res["warming"] == 1
    assert res["skipped_not_ingested"] == 1
    await asyncio.sleep(0.15)
    assert mgr.status()["warmed"] == 1
    await mgr.stop()

    app = FastAPI()
    app.include_router(paper_rag_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        r_st = await ac.get("/api/v1/rag/cache-status")
        assert r_st.status_code == 200
        body = r_st.json()
        assert set(body.keys()) >= {"memory", "redis", "active_workspace", "backfill"}

    await engine.dispose()


@pytest.mark.asyncio
async def test_performance_5_papers_process_warm(tmp_path):
    """Process-warm 5 x 500 x 768 must complete well under 150 ms median and >= 5x faster than reference."""
    engine, factory = _make_file_db(tmp_path, "perf.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    rng = random.Random(7)
    dim = 768
    pids = [f"perf-p{i}" for i in range(5)]
    vocab = ["transformer", "attention", "quantization", "cache", "matrix", "latency", "benchmark", "token", "layer", "loss"]
    async with factory() as db:
        for pid in pids:
            db.add(PaperDocumentModel(id=pid, title=pid, embedding_state="full", embedding_model="m"))
            for i in range(500):
                vec = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
                db.add(PaperChunkModel(
                    id=f"{pid}_c{i}",
                    paper_id=pid,
                    chunk_index=i,
                    content=" ".join(rng.choice(vocab) for _ in range(25)),
                    page_number=(i // 5) + 1,
                    section="S",
                    token_count=25,
                    embedding_json=vec,
                    embedding_blob=vec_to_blob(vec),
                    embedding_model="m",
                    embedding_dim=dim,
                ))
        await db.commit()

    q_vec = [rng.uniform(-1.0, 1.0) for _ in range(dim)]
    emb = MagicMock(model="m", health=AsyncMock(return_value=EmbedderHealth(True, "m", dim, None, "now")), embed_text=AsyncMock(return_value=q_vec))
    ret = HybridRetriever(embedding_provider=emb, active_cache=False, index_cache=PaperIndexCache())

    async with factory() as db:
        # Warm process cache
        await ret.retrieve_multi(pids, "transformer attention cache", db)
        warm_times = []
        for _ in range(5):
            t0 = time.perf_counter()
            await ret.retrieve_multi(pids, "transformer attention cache", db)
            warm_times.append((time.perf_counter() - t0) * 1000.0)
        t_ref0 = time.perf_counter()
        await ret.retrieve_multi_reference(pids, "transformer attention cache", db)
        ref_ms = (time.perf_counter() - t_ref0) * 1000.0

    med_warm = statistics.median(warm_times)
    assert med_warm < 150.0, f"Expected process-warm < 150 ms, got {med_warm:.2f} ms"
    assert ref_ms / max(med_warm, 0.01) >= 5.0, f"Expected >=5x speedup vs ref ({ref_ms:.1f} vs {med_warm:.1f} ms)"

    await engine.dispose()
