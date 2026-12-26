#!/usr/bin/env python3
"""
scripts/bench_analysis.py
Offline benchmark comparing Paper Analysis extraction modes:
  per_field (8 calls) vs grouped (3 calls) vs single (1 call)
for 1 and 5 papers under the per-provider concurrency limiter.

Simulates CLI-style fixed overhead (default 3000 ms/call) + generation time (tokens/sec).
Uses a tiny time-scale factor internally? No — by default runs with real scaled asyncio sleep
or configurable --scale (default 1.0 = exact simulated timing; use --scale 0.01 for fast runs,
reporting scaled-back wall-clock & TTFT in ms).

Usage:
  python3 scripts/bench_analysis.py
  python3 scripts/bench_analysis.py --overhead-ms 3000 --tps 80 --provider agy --scale 0.05
"""

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import AsyncGenerator, List, Optional, Union
from unittest.mock import AsyncMock, MagicMock

# Ensure repo root is importable
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.analysis.constants import BATCH_FIELD_ORDER, FIELD_KEYS
from src.analysis.service import (
    analyze_paper_stream,
    get_provider_concurrency_limit,
    reset_analysis_runtime_state,
)
from src.core.database import Base
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.providers.base import ChatMessage, Usage


def _field_payload(fk: str) -> dict:
    return {
        "summary": f"Concise summary for {fk} citing exact paper findings.",
        "detail": (
            f"- Key finding one for {fk} with 94.2% score [p.1 · Abstract].\n"
            f"- Secondary detail for {fk} on baseline comparison [p.2 · Method]."
        ),
    }


class MockLatencyProvider:
    """Offline mock LLM provider with fixed call overhead + streaming token rate."""

    def __init__(self, overhead_ms: float = 3000.0, tps: float = 80.0, scale: float = 1.0) -> None:
        self.overhead_ms = overhead_ms
        self.tps = max(1.0, tps)
        self.scale = scale

    async def stream_chat_ex(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        temperature: float = 0.2,
        **kwargs,
    ) -> AsyncGenerator[Union[str, Usage], None]:
        user_text = messages[-1].content if messages else ""
        if "Return JSON object with ONLY these keys" in user_text:
            header = user_text.split("IN THIS ORDER:", 1)[1].splitlines()[0]
            keys = [k.strip() for k in header.split(",") if k.strip() in FIELD_KEYS]
            ordered = [k for k in BATCH_FIELD_ORDER if k in keys]
            payload_text = json.dumps({k: _field_payload(k) for k in ordered})
        else:
            payload_text = json.dumps(_field_payload("single"))

        # Fixed CLI/subprocess overhead
        await asyncio.sleep((self.overhead_ms / 1000.0) * self.scale)

        # Stream in ~40-char chunks (~10 tokens) at configured tokens/sec
        est_tokens = max(1, len(payload_text) // 4)
        chunk_size = 40
        chunks = [payload_text[i : i + chunk_size] for i in range(0, len(payload_text), chunk_size)]
        per_chunk_s = ((est_tokens / self.tps) / max(1, len(chunks))) * self.scale
        for ch in chunks:
            await asyncio.sleep(per_chunk_s)
            yield ch
        yield Usage(prompt_tokens=max(1, len(user_text) // 4), completion_tokens=est_tokens)

    async def complete_ex(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        temperature: float = 0.2,
        **kwargs,
    ):
        parts = []
        usage = None
        async for item in self.stream_chat_ex(messages, model=model, temperature=temperature, **kwargs):
            if isinstance(item, Usage):
                usage = item
            else:
                parts.append(item)
        return "".join(parts), usage


async def _run_case(
    *,
    mode: str,
    num_papers: int,
    provider_id: str,
    overhead_ms: float,
    tps: float,
    scale: float,
) -> dict:
    reset_analysis_runtime_state()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "bench.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", echo=False)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with factory() as db:
            for i in range(num_papers):
                pid = f"bench-p{i}"
                db.add(PaperDocumentModel(id=pid, title=f"Paper {i}", abstract=f"Abstract {i}."))
                db.add(PaperChunkModel(
                    id=f"{pid}_c0", paper_id=pid, chunk_index=0,
                    content="Method uses attention with 94.2% F1.", page_number=2, section="Method", token_count=8,
                ))
            await db.commit()

        retriever = MagicMock()
        retriever.retrieve = AsyncMock(return_value=[
            {"chunk_id": "c0", "chunk_index": 0, "page_number": 2, "section": "Method", "content": "Method uses attention with 94.2% F1."},
        ])
        provider = MockLatencyProvider(overhead_ms=overhead_ms, tps=tps, scale=scale)

        t0 = time.perf_counter()
        first_cell_ms: Optional[float] = None
        total_calls = 0

        # Frontend allows up to 3 concurrent streams
        stream_sem = asyncio.Semaphore(3)

        async def _one(i: int) -> None:
            nonlocal first_cell_ms, total_calls
            async with stream_sem:
                async with factory() as db:
                    async for ev, payload in analyze_paper_stream(
                        db=db,
                        canonical_id=f"bench-p{i}",
                        paper_title=f"Paper {i}",
                        abstract_text=f"Abstract {i}.",
                        fields=list(FIELD_KEYS),
                        force=True,
                        provider_id=provider_id,
                        model_name="gemini-4-hydrogen-medium",
                        provider=provider,
                        retriever=retriever,
                        mode=mode,
                    ):
                        if ev == "field" and first_cell_ms is None:
                            first_cell_ms = ((time.perf_counter() - t0) * 1000.0) / scale
                        if ev == "done":
                            total_calls += int((payload.get("timings") or {}).get("llm_calls", 0))

        await asyncio.gather(*[_one(i) for i in range(num_papers)])
        wall_ms = ((time.perf_counter() - t0) * 1000.0) / scale
        await engine.dispose()

        return {
            "mode": mode,
            "papers": num_papers,
            "calls": total_calls,
            "wall_s": wall_ms / 1000.0,
            "ttft_s": (first_cell_ms or wall_ms) / 1000.0,
        }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--overhead-ms", type=float, default=3000.0)
    parser.add_argument("--tps", type=float, default=80.0)
    parser.add_argument("--provider", type=str, default="agy")
    parser.add_argument("--scale", type=float, default=0.02, help="Sleep scaling factor for fast offline runs")
    args = parser.parse_args()

    limit = get_provider_concurrency_limit(args.provider)
    print(f"Benchmark: provider={args.provider} (limit={limit}), overhead={args.overhead_ms:.0f}ms/call, tps={args.tps:.0f}, scale={args.scale}")
    print(f"{'Mode':<12} {'Papers':>6} {'Calls':>6} {'Wall (s)':>10} {'First cell (s)':>16}")
    print("-" * 54)
    for papers in (1, 5):
        for mode in ("per_field", "grouped", "single"):
            r = await _run_case(
                mode=mode,
                num_papers=papers,
                provider_id=args.provider,
                overhead_ms=args.overhead_ms,
                tps=args.tps,
                scale=args.scale,
            )
            print(f"{r['mode']:<12} {r['papers']:>6} {r['calls']:>6} {r['wall_s']:>10.2f} {r['ttft_s']:>16.2f}")


if __name__ == "__main__":
    asyncio.run(main())
