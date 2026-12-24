#!/usr/bin/env python3
"""Honest benchmark for HybridRetriever (Task I4c).

Timing pass runs with tracemalloc OFF (median & p95 of 7 runs; 1 warmup discarded
for warm cases). Memory pass runs separately with tracemalloc ON + RSS delta.
Prints real Redis PING status and per-stage breakdown for every case.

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
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.database import Base
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.embeddings import EmbedderHealth
from src.rag.retriever import HybridRetriever
from src.rag.vecstore import vec_to_blob

NUM_PAPERS = 5
CHUNKS_PER_PAPER = 500
DIM = 768
MODEL_NAME = "nomic-embed-text"
RUNS = 7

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


async def _populate_db(factory):
    rng = random.Random(42)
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
                db.add(
                    PaperChunkModel(
                        id=f"{pid}_c{c_idx}",
                        paper_id=pid,
                        chunk_index=c_idx,
                        content=_make_text(rng, c_idx),
                        page_number=(c_idx // 5) + 1,
                        section=f"Section {(c_idx // 50) + 1}",
                        token_count=45,
                        embedding_json=vec,
                        embedding_blob=vec_to_blob(vec),
                        embedding_model=MODEL_NAME,
                        embedding_dim=DIM,
                    )
                )
        await db.commit()
    return paper_ids, _make_vec(rng, DIM)


def _rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def _p95(vals: List[float]) -> float:
    s = sorted(vals)
    idx = min(len(s) - 1, int(round(0.95 * (len(s) - 1))))
    return s[idx]


async def _bench_case(label: str, coro_factory, *, before_each=None, warmup: bool = False, runs: int = RUNS):
    if warmup:
        if before_each is not None:
            await before_each()
        await coro_factory()

    # Timing pass: tracemalloc strictly OFF
    times_ms: List[float] = []
    stage_samples: List[Dict[str, Any]] = []
    for _ in range(runs):
        if before_each is not None:
            await before_each()
        gc.collect()
        t0 = time.perf_counter()
        res = await coro_factory()
        times_ms.append((time.perf_counter() - t0) * 1000.0)
        if res is not None and hasattr(res, "timings") and res.timings:
            stage_samples.append(res.timings)

    # Separate memory pass: tracemalloc ON
    if before_each is not None:
        await before_each()
    gc.collect()
    rss_before = _rss_mb()
    tracemalloc.start()
    await coro_factory()
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_delta = _rss_mb() - rss_before

    med = statistics.median(times_ms)
    p95 = _p95(times_ms)
    print(
        f"{label:<26} | med={med:8.2f} ms | p95={p95:8.2f} ms | "
        f"peak_py={peak_bytes / (1024 * 1024):6.2f} MB | rss_d={rss_delta:5.2f} MB"
    )
    if stage_samples:
        keys = [
            "redis_text_ms", "redis_binary_ms", "db_load_ms",
            "blob_to_numpy_ms", "normalize_ms", "tokenize_bm25_build_ms",
            "vector_score_ms", "bm25_score_ms", "merge_ms",
        ]
        parts = []
        for k in keys:
            vals = [float(s.get(k, 0.0)) for s in stage_samples]
            mv = statistics.median(vals)
            if mv > 0.0:
                parts.append(f"{k}={mv:.2f}")
        if parts:
            print("    stages(med ms): " + ", ".join(parts))


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "bench.db")
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        paper_ids, query_vec = await _populate_db(factory)
        query_text = "transformer attention quantization cache latency"

        emb = MagicMock()
        emb.model = MODEL_NAME
        emb.health = AsyncMock(return_value=EmbedderHealth(True, MODEL_NAME, DIM, None, "now"))
        emb.embed_text = AsyncMock(return_value=query_vec)

        from src.rag.index_cache import get_index_cache
        idx_cache = get_index_cache()
        no_redis_ret = HybridRetriever(embedding_provider=emb, active_cache=False)

        # Explicit Redis PING check
        redis_cache = None
        try:
            from src.rag.active_cache import ActivePaperCache
            rc = ActivePaperCache(enabled=True)
            cli = await rc.get_client()
            pong = await cli.ping() if cli is not None else False
            print(f"Redis PING: {'OK (PONG)' if pong else 'FAILED'}")
            if pong:
                redis_cache = rc
        except Exception as exc:
            print(f"Redis PING: FAILED ({exc})")

        print(f"Benchmark: {NUM_PAPERS} papers x {CHUNKS_PER_PAPER} chunks x {DIM} dims (tracemalloc OFF timing, median/p95 of {RUNS})")
        print("-" * 100)

        async def _clear_proc():
            idx_cache.clear()

        async def _one():
            async with factory() as db:
                return await no_redis_ret.retrieve(paper_ids[0], query_text, db)

        async def _five():
            async with factory() as db:
                return await no_redis_ret.retrieve_multi(paper_ids, query_text, db)

        await _bench_case("1p cold (SQLite)", _one, before_each=_clear_proc)
        await _bench_case("1p process-warm", _one, warmup=True)
        await _bench_case("5p cold (SQLite)", _five, before_each=_clear_proc)
        await _bench_case("5p process-warm", _five, warmup=True)

        # Reference baseline (3 runs so it completes quickly)
        async def _one_ref():
            async with factory() as db:
                return await no_redis_ret.retrieve_reference(paper_ids[0], query_text, db)

        async def _five_ref():
            async with factory() as db:
                return await no_redis_ret.retrieve_multi_reference(paper_ids, query_text, db)

        await _bench_case("1p REFERENCE (pure-py)", _one_ref, runs=3)
        await _bench_case("5p REFERENCE (pure-py)", _five_ref, runs=3)

        if redis_cache is not None:
            redis_ret = HybridRetriever(embedding_provider=emb, active_cache=redis_cache)
            async with factory() as db:
                for pid in paper_ids:
                    await redis_cache.load_paper(pid, db)
                    idx_cache.clear()
                    # Trigger one build so binary + bm25 keys are populated in Redis
                    await redis_ret.retrieve(pid, query_text, db)

            async def _one_redis():
                async with factory() as db:
                    return await redis_ret.retrieve(paper_ids[0], query_text, db)

            async def _five_redis():
                async with factory() as db:
                    return await redis_ret.retrieve_multi(paper_ids, query_text, db)

            await _bench_case("1p redis-warm", _one_redis, before_each=_clear_proc)
            await _bench_case("5p redis-warm", _five_redis, before_each=_clear_proc)

            for pid in paper_ids:
                await redis_cache.invalidate_paper(pid)
        else:
            print("redis-warm skipped (Redis unavailable)")

        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
