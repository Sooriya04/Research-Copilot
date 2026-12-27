#!/usr/bin/env python3
"""
scripts/check_idea.py
CLI helper to run a prior-art check directly for one research idea.

Usage:
  python3 scripts/check_idea.py "<title>" "<summary>" [--provider X --model Y --force]
"""

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.novelty.prior_art import IdeaInput, check_idea_with_timings


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run evidence-backed prior-art check for an idea.")
    parser.add_argument("title", help="Idea title (<=200 chars)")
    parser.add_argument("summary", help="Idea summary (<=1200 chars)")
    parser.add_argument("--provider", default=None, help="LLM provider id")
    parser.add_argument("--model", default=None, help="LLM model id")
    parser.add_argument("--recent-months", type=int, default=12)
    parser.add_argument("--max-candidates", type=int, default=12)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    idea = IdeaInput(title=args.title[:200], summary=args.summary[:1200])
    verdict, timings = await check_idea_with_timings(
        idea,
        provider=args.provider,
        model=args.model,
        recent_months=args.recent_months,
        max_candidates=args.max_candidates,
        force=args.force,
    )

    print(f"\nVERDICT: {verdict.status}")
    print(f"SUMMARY: {verdict.summary}")
    print(f"TIMINGS: {timings}")
    print("\nQUERIES:")
    for q in verdict.coverage.queries:
        print(f"  - {q}")

    cov = verdict.coverage
    print(
        f"\nCOVERAGE: papers_searched={cov.papers_searched}, judged={cov.candidates_judged}, "
        f"no_abstract={cov.candidates_without_abstract}, recent_seen={cov.recent_papers_seen} "
        f"(last {cov.recent_window_months}m)"
    )
    for s in cov.sources:
        print(f"  source {s.name}: {s.status} ({s.count})")
    if cov.caveats:
        print(f"  caveats: {'; '.join(cov.caveats)}")

    print("\nCLOSEST PAPERS:")
    if not verdict.closest:
        print("  (none)")
    for i, p in enumerate(verdict.closest, start=1):
        print(f"  {i}. [{p.label}] {p.title} ({p.year or 'n/d'}) recent={p.recent} sources={p.sources}")
        if p.overlaps:
            print(f"     overlaps: {', '.join(p.overlaps)}")
        if p.quote and p.quote_verified:
            print(f"     quote (verified): \"{p.quote}\"")
        if p.differs:
            print(f"     differs: {p.differs}")


if __name__ == "__main__":
    asyncio.run(main())
