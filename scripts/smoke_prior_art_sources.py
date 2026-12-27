#!/usr/bin/env python3
"""
scripts/smoke_prior_art_sources.py
Offline-safe smoke/benchmark script for prior-art search sources
(Semantic Scholar, OpenAlex, Searqon).

Skips unavailable/unreachable sources cleanly and never fails CI (always exits 0).
Runs the 8 canonical title queries + 4 topic queries and prints hit rates,
median latency, overlap, and unique contribution counts per source.
"""

import asyncio
from pathlib import Path
import statistics
import sys
import time
from typing import Dict, List, Set

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.novelty.sources import (
    SourcePaper,
    get_sources,
    normalize_title,
)

TITLE_QUERIES: List[str] = [
    "Attention Is All You Need",
    "LoRA: Low-Rank Adaptation of Large Language Models",
    "QLoRA: Efficient Finetuning of Quantized LLMs",
    "EfficientQAT: Efficient Quantization-Aware Training for Large Language Models",
    "Direct Preference Optimization: Your Language Model is Secretly a Reward Model",
    "Sparse Autoencoders Find Highly Interpretable Features in Language Models",
    "FlashAttention: Fast and Memory-Efficient Exact Attention with IO-Awareness",
    "Mamba: Linear-Time Sequence Modeling with Selective State Spaces",
]

TOPIC_QUERIES: List[str] = [
    "sparse autoencoder steering large language models",
    "quantization-aware training low-bit LLM",
    "retrieval augmented generation evaluation benchmark",
    "diffusion model concept erasure",
]


def _paper_key(p: SourcePaper) -> str:
    if p.doi:
        return f"doi:{p.doi.lower()}"
    if p.arxiv_id:
        return f"arxiv:{p.arxiv_id.lower()}"
    if p.openalex_id:
        return f"oa:{p.openalex_id.upper()}"
    return f"title:{normalize_title(p.title)}"


def _title_hit_top5(query: str, items: List[SourcePaper]) -> bool:
    nq = normalize_title(query)
    for p in items[:5]:
        nt = normalize_title(p.title)
        if nt == nq or (nq and (nq in nt or nt in nq)):
            return True
    return False


async def main() -> None:
    sources = get_sources(["semantic_scholar", "openalex", "searqon"])
    hits: Dict[str, int] = {}
    latencies: Dict[str, List[float]] = {}
    topic_keys_by_source: Dict[str, Set[str]] = {}
    topic_results_by_source: Dict[str, Dict[str, List[SourcePaper]]] = {}

    for src in sources:
        hits[src.name] = 0
        latencies[src.name] = []
        topic_keys_by_source[src.name] = set()
        topic_results_by_source[src.name] = {}

        if not src.enabled:
            print(f"[{src.name}] SKIPPED ({src.note or 'disabled'})")
            continue

        print(f"\n=== {src.name} (configured={src.configured}, note={src.note}) ===")
        print(f"{'Title query':<55} {'Hit@5':>6} {'Count':>6} {'ms':>8}")
        print("-" * 80)
        for q in TITLE_QUERIES:
            t0 = time.perf_counter()
            try:
                items = await src.search(q, limit=5)
                ms = (time.perf_counter() - t0) * 1000.0
                latencies[src.name].append(ms)
                ok = _title_hit_top5(q, items)
                if ok:
                    hits[src.name] += 1
                print(f"{q[:53]:<55} {('YES' if ok else 'NO'):>6} {len(items):>6} {ms:>8.1f}")
            except Exception as exc:
                ms = (time.perf_counter() - t0) * 1000.0
                print(f"{q[:53]:<55} {'ERR':>6} {0:>6} {ms:>8.1f}  ({type(exc).__name__})")

        print(f"\nTopic queries for {src.name}:")
        for q in TOPIC_QUERIES:
            t0 = time.perf_counter()
            try:
                items = await src.search(q, limit=5)
                ms = (time.perf_counter() - t0) * 1000.0
                latencies[src.name].append(ms)
                topic_results_by_source[src.name][q] = items
                for p in items:
                    topic_keys_by_source[src.name].add(_paper_key(p))
                top3 = " | ".join(p.title[:40] for p in items[:3])
                print(f"  - {q}: count={len(items)} ms={ms:.0f} top3=[{top3}]")
            except Exception as exc:
                print(f"  - {q}: ERROR ({type(exc).__name__})")

    print("\n=== SUMMARY ===")
    for src in sources:
        name = src.name
        my_keys = topic_keys_by_source.get(name, set())
        other_keys: Set[str] = set()
        for oname, okeys in topic_keys_by_source.items():
            if oname != name:
                other_keys |= okeys
        overlap = len(my_keys & other_keys)
        unique = len(my_keys - other_keys)
        med = statistics.median(latencies[name]) if latencies[name] else 0.0
        print(
            f"{name:<18} hit_rate={hits[name]}/{len(TITLE_QUERIES)} "
            f"median_ms={med:.1f} topic_overlap={overlap} unique_contrib={unique}"
        )


if __name__ == "__main__":
    asyncio.run(main())
