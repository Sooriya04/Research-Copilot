#!/usr/bin/env python3
"""
scripts/generate_ideas.py
CLI helper to generate verified research directions from Paper Analysis rows.

Usage:
  python3 scripts/generate_ideas.py <id1> <id2> <id3> [--count 8 --focus "..." --provider agy --model Y --force --no-analysis]
"""

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.database import AsyncSessionLocal
from src.novelty.ideation import generate_ideas


async def main() -> None:
    parser = argparse.ArgumentParser(description="Generate verified ideas from Paper Analysis.")
    parser.add_argument("paper_ids", nargs="+", help="1-8 paper IDs")
    parser.add_argument("--count", type=int, default=8)
    parser.add_argument("--focus", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--no-analysis", action="store_true", help="Use only stored analysis rows")
    args = parser.parse_args()

    async with AsyncSessionLocal() as db:
        res = await generate_ideas(
            args.paper_ids,
            db=db,
            count=args.count,
            focus=args.focus,
            provider=args.provider,
            model=args.model,
            ensure_analysis=not args.no_analysis,
            force=args.force,
        )

    print(f"\nPAPERS ({len(res.papers)}):")
    for p in res.papers:
        print(f"  P{p.paper_index}: {p.paper_title} [{p.analysis_state}{', stale' if p.stale else ''}]")

    if res.warnings:
        print("\nWARNINGS:")
        for w in res.warnings:
            print(f"  - {w}")

    print(f"\nIDEAS ({len(res.ideas)}, cached={res.cached}, params={res.params}):")
    for i, card in enumerate(res.ideas, start=1):
        print(f"\n  {i}. [{card.strategy}] {card.title} ({card.id}, {card.evidence_level})")
        print(f"     summary: {card.summary}")
        print(f"     rationale: {card.rationale}")
        if card.warnings:
            print(f"     warnings: {'; '.join(card.warnings)}")
        for r in card.refs:
            q_part = f' "{r.quote}"' if r.quote_verified and r.quote else " (quote unverified)"
            print(f"     ref: P{r.paper_index}:{r.field}{q_part}")

    print(f"\nDROPPED ({len(res.dropped)}):")
    for d in res.dropped:
        print(f"  - {d.title}: {d.reason}")


if __name__ == "__main__":
    asyncio.run(main())
