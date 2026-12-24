"""Tests for Task I4c: persisted BM25 blobs, pipelined Redis bundle, loading order, and live cache-status PING."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.routes_paper_rag import router as paper_rag_router
from src.core.database import Base
from src.core.models import PaperBM25Model, PaperChunkModel, PaperDocumentModel
from src.rag.active_cache import ActivePaperCache
from src.rag.embeddings import EmbedderHealth
from src.rag.index_cache import (
    PaperIndexCache,
    TOKENIZER_VERSION,
    deserialize_bm25_blob,
    serialize_bm25_blob,
    version_hash,
)
from src.rag.redis_client import RecoveringRedisClient
from src.rag.retriever import HybridRetriever
from src.rag.vecstore import vec_to_blob


def _make_file_db(tmp_path, name="i4c.db"):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


class _CountingBinaryRedis:
    def __init__(self):
        self.store = {}
        self.mget_calls = 0
        self.get_calls = 0

    async def ping(self):
        return True

    async def mget(self, *keys):
        self.mget_calls += 1
        return [self.store.get(k) for k in keys]

    async def get(self, key):
        self.get_calls += 1
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        return True

    async def delete(self, *keys):
        for k in keys:
            self.store.pop(k, None)
        return len(keys)

    async def scan_iter(self, match="*"):
        import fnmatch
        for k in list(self.store.keys()):
            ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
            if fnmatch.fnmatch(ks, match):
                yield k

    def pipeline(self):
        return _Pipe(self)


class _Pipe:
    def __init__(self, r):
        self.r = r
        self.ops = []

    def set(self, k, v, ex=None):
        self.ops.append(("set", k, v, ex))
        return self

    async def execute(self):
        for _, k, v, ex in self.ops:
            await self.r.set(k, v, ex=ex)
        self.ops.clear()
        return []


def test_bm25_blob_roundtrip_and_version_mismatch():
    from collections import Counter
    tfs = (Counter({"transformer": 2, "attention": 1}), Counter({"cache": 1}))
    lens = (3, 1)
    df = {"transformer": 1, "attention": 1, "cache": 1}
    blob = serialize_bm25_blob(tfs, lens, df, 4, tokenizer_version=TOKENIZER_VERSION)
    assert isinstance(blob, bytes)
    # Must NOT be pickle magic
    assert not blob.startswith(b"\x80")

    loaded = deserialize_bm25_blob(blob, expected_tokenizer_version=TOKENIZER_VERSION)
    assert loaded is not None
    assert loaded[0] == tfs
    assert loaded[1] == lens
    assert loaded[2] == df
    assert loaded[3] == 4

    # Tokenizer version mismatch -> miss (None)
    assert deserialize_bm25_blob(blob, expected_tokenizer_version="v999") is None
    # Corrupt bytes -> miss (None)
    assert deserialize_bm25_blob(b"corrupt") is None


@pytest.mark.asyncio
async def test_loading_order_skips_tokenization_and_uses_single_mget(tmp_path):
    engine, factory = _make_file_db(tmp_path, "order.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    model = "nomic-embed-text"
    dim = 4
    async with factory() as db:
        db.add(PaperDocumentModel(id="po", title="Order Paper", embedding_state="full", embedding_model=model))
        for i in range(3):
            v = [float(i + 1), 0.5, 0.25, 0.0]
            db.add(PaperChunkModel(
                id=f"po_c{i}",
                paper_id="po",
                chunk_index=i,
                content=f"transformer attention layer {i} cache",
                page_number=i + 1,
                section="Body",
                token_count=5,
                embedding_blob=vec_to_blob(v),
                embedding_model=model,
                embedding_dim=dim,
            ))
        await db.commit()

    fake_text = _CountingBinaryRedis()
    fake_bin = _CountingBinaryRedis()
    cache = ActivePaperCache(redis_client=fake_text, binary_redis_client=fake_bin, enabled=True)
    idx_cache = PaperIndexCache()

    # 1. All-miss builds from SQLite and persists BM25 blob to both SQLite and Redis
    async with factory() as db:
        await cache.load_paper("po", db)
        # Mirror text chunks into fake_bin so single MGET returns all 4 keys
        fake_bin.store[cache._chunks_key("po")] = fake_text.store[cache._chunks_key("po")].encode("utf-8")
        idx_sqlite = await idx_cache.get_or_build("po", db, provider_model=model, active_cache=cache)
        assert idx_sqlite.source == "sqlite"
        bm_row = await db.get(PaperBM25Model, "po")
        assert bm_row is not None
        assert bm_row.tokenizer_version == TOKENIZER_VERSION

    # 2. Memory hit skips Redis entirely
    fake_bin.mget_calls = 0
    async with factory() as db:
        idx_mem = await idx_cache.get_or_build("po", db, provider_model=model, active_cache=cache)
        assert idx_mem is idx_sqlite
        assert fake_bin.mget_calls == 0

    # 3. Redis hit uses ONE MGET round trip and NEVER calls tokenize_for_bm25
    idx_cache.invalidate("po")
    with patch("src.rag.index_cache.tokenize_for_bm25", side_effect=AssertionError("should not tokenize on Redis BM25 hit")):
        async with factory() as db:
            idx_redis = await idx_cache.get_or_build("po", db, provider_model=model, active_cache=cache)
            assert idx_redis.source == "redis"
            assert fake_bin.mget_calls == 1
            assert np.allclose(idx_redis.matrix, idx_sqlite.matrix)
            assert idx_redis.timings["tokenize_bm25_build_ms"] == 0.0

    # 4. SQLite paper_bm25 hit (Redis empty) also skips tokenization
    idx_cache.invalidate("po")
    fake_bin.store.clear()
    with patch("src.rag.index_cache.tokenize_for_bm25", side_effect=AssertionError("should not tokenize on SQLite BM25 hit")):
        async with factory() as db:
            idx_db_bm = await idx_cache.get_or_build("po", db, provider_model=model, active_cache=cache)
            assert idx_db_bm.source == "sqlite"
            assert idx_db_bm.timings["tokenize_bm25_build_ms"] == 0.0

    # 5. Invalidation deletes both emb* and bm25* keys
    await cache.invalidate_paper("po")
    assert not any(":bm25:" in str(k) or ":emb:" in str(k) for k in fake_bin.store.keys())

    await engine.dispose()


@pytest.mark.asyncio
async def test_cache_status_real_ping_and_last_error():
    up_cli = MagicMock()
    up_cli.ping = AsyncMock(return_value=True)
    up_cli.scan_iter = _CountingBinaryRedis().scan_iter
    up_mgr = RecoveringRedisClient(text_client=up_cli, binary_client=up_cli, enabled=True)
    up_cache = ActivePaperCache(redis_client=up_cli, binary_redis_client=up_cli, redis_manager=up_mgr, enabled=True)

    app = FastAPI()
    app.include_router(paper_rag_router)
    with patch("src.api.routes_paper_rag.active_cache", up_cache):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r_up = await ac.get("/api/v1/rag/cache-status")
            assert r_up.status_code == 200
            assert r_up.json()["redis"]["available"] is True
            assert r_up.json()["redis"]["last_error"] is None

    down_cli = MagicMock()
    down_cli.ping = AsyncMock(side_effect=ConnectionError("refused"))
    down_mgr = RecoveringRedisClient(text_client=down_cli, binary_client=down_cli, enabled=True)
    down_cache = ActivePaperCache(redis_client=down_cli, binary_redis_client=down_cli, redis_manager=down_mgr, enabled=True)
    with patch("src.api.routes_paper_rag.active_cache", down_cache):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            r_down = await ac.get("/api/v1/rag/cache-status")
            assert r_down.status_code == 200
            assert r_down.json()["redis"]["available"] is False
            assert r_down.json()["redis"]["last_error"]
