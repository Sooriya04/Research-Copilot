#!/usr/bin/env python3
"""
scripts/cleanup_novelty_data.py
One-off idempotent cleanup script for fake/heuristic novelty data in SQLite.
NOT run at app startup.

Deletes:
- Rows in `novelty_proposals` where engine='heuristic', OR extra_json has
  evidence_status='heuristic_fallback', OR grounded_paper_ids contains any
  placeholder id starting with 'baseline-' or 'sota-'.
- All rows in `graph_novelty_cache` (regenerable cache).

Usage:
  python3 scripts/cleanup_novelty_data.py --dry-run
  python3 scripts/cleanup_novelty_data.py
"""

import argparse
import json
import sqlite3
from pathlib import Path


def _is_fake_proposal(engine: str | None, grounded_raw: str | None, extra_raw: str | None) -> bool:
    if (engine or "").strip().lower() == "heuristic":
        return True
    if extra_raw:
        try:
            extra = json.loads(extra_raw)
            if isinstance(extra, dict) and extra.get("evidence_status") == "heuristic_fallback":
                return True
        except Exception:
            pass
    if grounded_raw:
        try:
            pids = json.loads(grounded_raw)
            if isinstance(pids, list):
                for pid in pids:
                    s = str(pid or "").strip().lower()
                    if s.startswith("baseline-") or s.startswith("sota-"):
                        return True
        except Exception:
            pass
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean fake/heuristic novelty rows from SQLite.")
    parser.add_argument("--db", default="data/research_copilot.db", help="Path to SQLite database")
    parser.add_argument("--dry-run", action="store_true", help="Print counts without deleting")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    con = sqlite3.connect(str(db_path))
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

        prop_before = cur.execute("SELECT COUNT(*) FROM novelty_proposals").fetchone()[0] if "novelty_proposals" in tables else 0
        cache_before = cur.execute("SELECT COUNT(*) FROM graph_novelty_cache").fetchone()[0] if "graph_novelty_cache" in tables else 0

        fake_ids: list[str] = []
        if "novelty_proposals" in tables:
            cols = {r[1] for r in cur.execute("PRAGMA table_info(novelty_proposals)").fetchall()}
            extra_expr = "extra_json" if "extra_json" in cols else "NULL"
            rows = cur.execute(f"SELECT id, engine, grounded_paper_ids, {extra_expr} FROM novelty_proposals").fetchall()
            for rid, engine, grounded_raw, extra_raw in rows:
                if _is_fake_proposal(engine, grounded_raw, extra_raw):
                    fake_ids.append(rid)

        print(f"DB: {db_path} ({'DRY RUN' if args.dry_run else 'LIVE'})")
        print(f"Before: novelty_proposals={prop_before}, graph_novelty_cache={cache_before}")
        print(f"To delete: fake_novelty_proposals={len(fake_ids)}, graph_novelty_cache={cache_before}")

        if not args.dry_run:
            if fake_ids:
                cur.executemany("DELETE FROM novelty_proposals WHERE id = ?", [(rid,) for rid in fake_ids])
            if "graph_novelty_cache" in tables:
                cur.execute("DELETE FROM graph_novelty_cache")
            con.commit()

            prop_after = cur.execute("SELECT COUNT(*) FROM novelty_proposals").fetchone()[0] if "novelty_proposals" in tables else 0
            cache_after = cur.execute("SELECT COUNT(*) FROM graph_novelty_cache").fetchone()[0] if "graph_novelty_cache" in tables else 0
            print(f"After:  novelty_proposals={prop_after}, graph_novelty_cache={cache_after}")
        else:
            print(f"After (projected): novelty_proposals={prop_before - len(fake_ids)}, graph_novelty_cache=0")
    finally:
        con.close()


if __name__ == "__main__":
    main()
