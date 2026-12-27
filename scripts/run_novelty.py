#!/usr/bin/env python3
"""
scripts/run_novelty.py
CLI runner for Novelty Pipeline v2 (ideation -> prior-art check -> SQLite persistence).

Usage:
  python3 scripts/run_novelty.py <id1> <id2> [--count 8 --focus "..." --provider agy --judge-model X --no-prior-art --force --workspace ws1]
"""

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.database import AsyncSessionLocal
from src.novelty.pipeline_v2 import run_novelty


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run end-to-end Novelty Pipeline v2.")
    parser.add_argument("paper_ids", nargs="+", help="1-8 paper IDs")
    parser.add_argument("--count", type=int, default=8)
    parser.add_argument("--focus", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--judge-model", default=None)
    parser.add_argument("--no-prior-art", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workspace", default=None)
    args = parser.parse_args()

    async def _print_event(stage: str, payload: dict) -> None:
        print(f"[{stage}] {payload.get('message') or payload.get('idea_id') or payload.get('run_id') or ''}".strip())

    async with AsyncSessionLocal() as db:
        res = await run_novelty(
            args.paper_ids,
            db=db,
            workspace_id=args.workspace,
            count=args.count,
            focus=args.focus,
            provider=args.provider,
            model=args.model,
            judge_model=args.judge_model,
            check_prior_art=not args.no_prior_art,
            force=args.force,
            on_event=_print_event,
        )

    print(f"\nRUN {res['id']} STATUS={res['status']} TIMINGS={res['timings']}")
    for i, item in enumerate(res.get("ideas") or [], start=1):
        card = item["card"]
        verdict = item.get("verdict") or {}
        print(f"\n  {i}. [{item.get('verdict_status') or item['check_status']}] {card['title']}")
        print(f"     summary: {card['summary']}")
        for cp in (verdict.get("closest") or [])[:3]:
            q = f' "{cp["quote"]}"' if cp.get("quote_verified") and cp.get("quote") else ""
            print(f"     closest: [{cp['label']}] {cp['title']} ({cp.get('year') or 'n/d'}){q}")


if __name__ == "__main__":
    asyncio.run(main())
