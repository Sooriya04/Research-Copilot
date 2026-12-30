#!/usr/bin/env python3
"""
scripts/cleanup_mismatched_pdfs.py
Detect and clean ingested papers whose PDF chunks do not match the paper's recorded title/authors.
NOT run at app startup.

Usage:
  python3 scripts/cleanup_mismatched_pdfs.py --dry-run
  python3 scripts/cleanup_mismatched_pdfs.py
"""

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ingest.pdf_source import _TITLE_STOPWORDS, _norm_ws  # noqa: E402


def is_chunk_header_mismatched(
    title: str | None,
    authors_json: str | None,
    header_text: str | None,
) -> tuple[bool, str]:
    """Return (mismatched, reason) by comparing recorded title/authors against opening chunk text."""
    expected_norm = _norm_ws(title)
    norm_text = _norm_ws(header_text)
    if len(expected_norm) < 8 or len(norm_text) < 40:
        return False, ""

    sig_tokens = [t for t in expected_norm.split() if len(t) >= 3 and t not in _TITLE_STOPWORDS]
    if sig_tokens:
        norm_tokens = set(norm_text.split())
        hits = sum(1 for t in sig_tokens if t in norm_tokens)
        if hits / len(sig_tokens) < 0.75:
            return True, f"low title token overlap ({hits}/{len(sig_tokens)})"

    raw_header = (header_text or "")[:2000]
    pattern = r"\s+".join(re.escape(tok) for tok in expected_norm.split())
    m = re.search(pattern, raw_header, flags=re.IGNORECASE)
    if m:
        after = raw_header[m.end():]
        same_line = after.split("\n", 1)[0].strip()
        # Look for extra title words before author list starts (stop at ALL-CAPS or comma-heavy author segment)
        extra_words = [w for w in _norm_ws(same_line).split() if len(w) >= 2]
        if len(extra_words) >= 2:
            authors: list[str] = []
            if authors_json:
                try:
                    parsed = json.loads(authors_json)
                    if isinstance(parsed, list):
                        authors = [str(a) for a in parsed if a]
                except Exception:
                    pass
            surnames = {
                a.strip().split()[-1].lower()
                for a in authors
                if a.strip() and len(a.strip().split()[-1]) >= 3
            }
            header_tokens = set(_norm_ws(raw_header).split())
            needed = max(1, (len(surnames) + 1) // 2) if surnames else 0
            if not surnames or len(surnames & header_tokens) < needed:
                return True, f"title extended on header ('{same_line[:60]}') without author match"

    return False, ""


def cleanup_database(db_path: Path, *, dry_run: bool = False) -> dict[str, int]:
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    con = sqlite3.connect(str(db_path))
    try:
        cur = con.cursor()
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "papers" not in tables or "chunks" not in tables:
            print("No papers/chunks tables found; nothing to clean.")
            return {"mismatched_papers": 0, "chunks_deleted": 0, "analyses_deleted": 0, "ingestions_deleted": 0}

        papers = cur.execute("SELECT id, title, authors_json FROM papers").fetchall()
        mismatched: list[tuple[str, str, str]] = []

        for pid, title, authors_json in papers:
            chunk_rows = cur.execute(
                "SELECT content FROM chunks WHERE paper_id = ? ORDER BY chunk_index ASC LIMIT 2",
                (pid,),
            ).fetchall()
            if not chunk_rows:
                continue
            header_text = "\n".join(r[0] or "" for r in chunk_rows)
            bad, reason = is_chunk_header_mismatched(title, authors_json, header_text)
            if bad:
                mismatched.append((pid, title or "", reason))

        print(f"DB: {db_path} ({'DRY RUN' if dry_run else 'LIVE'})")
        print(f"Scanned papers: {len(papers)}, Mismatched PDFs found: {len(mismatched)}")
        for pid, title, reason in mismatched:
            print(f"  - {pid} | {title} -> {reason}")

        stats = {
            "mismatched_papers": len(mismatched),
            "chunks_deleted": 0,
            "analyses_deleted": 0,
            "ingestions_deleted": 0,
        }

        if not mismatched or dry_run:
            return stats

        for pid, _, _ in mismatched:
            cur.execute("DELETE FROM chunks WHERE paper_id = ?", (pid,))
            stats["chunks_deleted"] += cur.rowcount

            if "paper_bm25" in tables:
                cur.execute("DELETE FROM paper_bm25 WHERE paper_id = ?", (pid,))

            if "paper_ingestions" in tables:
                cur.execute("DELETE FROM paper_ingestions WHERE paper_id = ?", (pid,))
                stats["ingestions_deleted"] += cur.rowcount

            if "paper_analyses" in tables:
                cur.execute("DELETE FROM paper_analyses WHERE paper_id = ?", (pid,))
                stats["analyses_deleted"] += cur.rowcount

            cur.execute("DELETE FROM papers WHERE id = ?", (pid,))

        con.commit()
        print(
            f"Cleaned: papers={stats['mismatched_papers']}, "
            f"chunks={stats['chunks_deleted']}, "
            f"analyses={stats['analyses_deleted']}, "
            f"ingestions={stats['ingestions_deleted']}"
        )
        return stats
    finally:
        con.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Clean mismatched PDF records from SQLite.")
    parser.add_argument("--db", default="data/research_copilot.db", help="Path to SQLite database")
    parser.add_argument("--dry-run", action="store_true", help="Report mismatches without deleting")
    args = parser.parse_args()
    cleanup_database(Path(args.db), dry_run=args.dry_run)


if __name__ == "__main__":
    main()
