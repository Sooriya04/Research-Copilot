#!/usr/bin/env python3
"""Benchmark HybridRetriever.retrieve (1 paper) and retrieve_multi (5 papers).

Synthesizes 500 chunks x 768 dims per paper in a temporary SQLite DB with a
deterministic seed, runs 5 iterations per mode, and prints median latency (ms),
Python tracemalloc peak (MB), and RSS delta (MB).

Usage:
    python3 scripts/bench_retrieval.py
"""

import asyncio
import gc
import os
import random
import resource
import statistics
import sys
import tempfile
import time
import tracemalloc
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

# Ensure repo root is importable when run directly
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.database import Base
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.embeddings import EmbedderHealth
from src.rag.retriever import HybridRetriever

NUM_PAPERS = 5
CHUNKS_PER_PAPER = 500
DIM = 768
MODEL_NAME = "nomic-embed-text"
RUNS = 5

VOCAB = [
    "transformer", "attention", "quantization", "gradient", "embedding", "retrieval",
    "latency", "throughput", "benchmark", "dataset", "token", "layer", "normalization",
    "softmax", "matrix", "sparse", "dense", "context", "window", "memory", "cache",
    "distillation", "pruning", "adapter", "lora", "scaling", "accuracy", "perplexity",
    "loss", "optimizer", "scheduler", "dropout", "encoder", "decoder", "reasoning",
    "citation", "grounding", "knowledge", "graph", "hypothesis", "experiment", "baseline",
    "ablation", "evaluation", "metric", "training", "inference", "batch", "precision",
    "fp16", "int4", "block", "kernel", "fusion", "alignment", "preference", "synthetic",
]


def _make_vec(rng: random.Random, dim: int = DIM) -> List[float]:
    return [rng.uniform(-1.0, 1.0) for _ in range(dim)]


def _make_text(rng: random.Random, idx: int) -> str:
    words = [rng.choice(VOCAB) for _ in range(42)]
    return f"Section paragraph {idx}: " + " ".join(words)


async def _populate_db(factory, use_blob: bool = False):
    rng = random.Random(42)
    vec_to_blob = None
    if use_blob:
        try:
            from src.rag.vecstore import vec_to_blob as _v2b
            vec_to_blob = _v2b
        except ImportError:
            vec_to_blob = None

    paper_ids = [f"bench-p{i}" for i in range(NUM_PAPERS)]
    async with factory() as db:
        for pid in paper_ids:
            db.add(
                PaperDocumentModel(
                    id=pid,
                    title=f"Synthetic Benchmark Paper {pid}",
                    embedding_state="full",
                    embedding_model=MODEL_NAME,
                )
            )
            for c_idx in range(CHUNKS_PER_PAPER):
                vec = _make_vec(rng, DIM)
                kwargs: dict[str, Any] = {
                    "id": f"{pid}_c{c_idx}",
                    "paper_id": pid,
                    "chunk_index": c_idx,
                    "content": _make_text(rng, c_idx),
                    "page_number": (c_idx // 5) + 1,
                    "section": f"Section {(c_idx // 50) + 1}",
                    "token_count": 45,
                    "embedding_json": vec,
                    "embedding_model": MODEL_NAME,
                    "embedding_dim": DIM,
                }
                if vec_to_blob is not None and hasattr(PaperChunkModel, "embedding_blob"):
                    kwargs["embedding_blob"] = vec_to_blob(vec)
                db.add(PaperChunkModel(**kwargs))
        await db.commit()
    return paper_ids, _make_vec(rng, DIM)


def _rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


async def _bench_case(label: str, coro_factory, before_each=None):
    times_ms = []
    peaks_mb = []
    rss_before = _rss_mb()
    for _ in range(RUNS):
        if before_each is not None:
            await before_each()
        gc.collect()
        tracemalloc.start()
        t0 = time.perf_counter()
        await coro_factory()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        times_ms.append(elapsed_ms)
        peaks_mb.append(peak_bytes / (1024 * 1024))
    rss_delta = _rss_mb() - rss_before
    print(
        f"{label:<28} | median={statistics.median(times_ms):8.2f} ms | "
        f"peak_py={statistics.median(peaks_mb):6.2f} MB | rss_delta={rss_delta:6.2f} MB"
    )


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "bench.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        paper_ids, query_vec = await _populate_db(factory, use_blob=True)
        query_text = "transformer attention quantization cache latency"

        emb = MagicMock()
        emb.model = MODEL_NAME
        emb.health = AsyncMock(return_value=EmbedderHealth(True, MODEL_NAME, DIM, None, "now"))
        emb.embed_text = AsyncMock(return_value=query_vec)

        has_index_cache = False
        try:
            from src.rag.index_cache import get_index_cache
            idx_cache = get_index_cache()
            has_index_cache = True
        except ImportError:
            idx_cache = None

        no_redis_retriever = HybridRetriever(embedding_provider=emb, active_cache=False)

        # Check Redis availability optionally
        redis_cache = None
        try:
            from src.rag.active_cache import ActivePaperCache
            rc = ActivePaperCache(enabled=True)
            cli = await rc.get_client()
            if cli is not None:
                redis_cache = rc
        except Exception:
            redis_cache = None

        print(f"Benchmark: {NUM_PAPERS} papers x {CHUNKS_PER_PAPER} chunks x {DIM} dims (median of {RUNS} runs)")
        print("-" * 92)

        async def _clear_proc():
            if has_index_cache and idx_cache is not None:
                idx_cache.clear()

        # 1 paper cold
        async def _one_cold():
            async with factory() as db:
                await no_redis_retriever.retrieve(paper_ids[0], query_text, db)

        await _bench_case("1p cold (SQLite)", _one_cold, before_each=_clear_proc)

        # 1 paper process-warm
        async with factory() as db:
            await no_redis_retriever.retrieve(paper_ids[0], query_text, db)
        await _bench_case("1p process-warm", _one_cold)

        # 5 papers cold
        async def _five_cold():
            async with factory() as db:
                await no_redis_retriever.retrieve_multi(paper_ids, query_text, db)

        await _bench_case("5p cold (SQLite)", _five_cold, before_each=_clear_proc)

        # 5 papers process-warm
        async with factory() as db:
            await no_redis_retriever.retrieve_multi(paper_ids, query_text, db)
        await _bench_case("5p process-warm", _five_cold)

        # Redis-warm (optional)
        if redis_cache is not None:
            redis_retriever = HybridRetriever(embedding_provider=emb, active_cache=redis_cache)
            async with factory() as db:
                for pid in paper_ids:
                    await redis_cache.load_paper(pid, db)
                    if has_index_cache and idx_cache is not None:
                        idx_cache.invalidate(pid)

            async def _one_redis():
                async with factory() as db:
                    await redis_retriever.retrieve(paper_ids[0], query_text, db)

            async def _five_redis():
                async with factory() as db:
                    await redis_retriever.retrieve_multi(paper_ids, query_text, db)

            await _bench_case("1p redis-warm", _one_redis, before_each=_clear_proc)
            await _bench_case("5p redis-warm", _five_redis, before_each=_clear_proc)

            for pid in paper_ids:
                await redis_cache.invalidate_paper(pid)
        else:
            print("redis-warm skipped (Redis unavailable)")

        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
