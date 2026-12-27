#!/usr/bin/env python3
"""
scripts/expand_idea.py
CLI helper to expand one persisted idea into a verified, versioned research proposal.

Usage:
  python3 scripts/expand_idea.py <run_id> <idea_id> [--provider agy --model Y --force --no-fulltext]
"""

import argparse
import asyncio
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.core.database import AsyncSessionLocal
from src.novelty.pipeline_v2 import get_default_run_store
from src.novelty.proposals import expand_idea, render_proposal_markdown


async def main() -> None:
    parser = argparse.ArgumentParser(description="Expand a persisted idea into a full research proposal.")
    parser.add_argument("run_id")
    parser.add_argument("idea_id")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--no-fulltext", action="store_true")
    args = parser.parse_args()

    async def _on_event(stage: str, payload: dict) -> None:
        if stage == "section":
            print(f"[section] {payload.get('key')}")
        elif stage == "status":
            print(f"[status] {payload.get('stage')}: {payload.get('message')}")

    async with AsyncSessionLocal() as db:
        saved = await expand_idea(
            args.run_id,
            args.idea_id,
            db=db,
            provider=args.provider,
            model=args.model,
            force=args.force,
            include_fulltext=not args.no_fulltext,
            on_event=_on_event,
        )

    idea_row = await get_default_run_store().get_idea(args.run_id, args.idea_id)
    closest = ((idea_row or {}).get("verdict") or {}).get("closest") or []
    print("\n" + render_proposal_markdown(
        saved["proposal"],
        closest_papers=closest,
        model=saved.get("model"),
        created_at=saved.get("created_at"),
    ))
    warnings = saved["proposal"].get("warnings") or []
    if warnings:
        print("WARNINGS:")
        for w in warnings:
            print(f"  - {w}")


if __name__ == "__main__":
    asyncio.run(main())
