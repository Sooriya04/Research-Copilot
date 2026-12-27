"""
src/novelty/proposals/store.py
File use: SQLite persistence for `novelty_proposals_v2` (versioned, max 5 versions per idea).
Never mutates `novelty_ideas` or old `novelty_proposals` tables.
"""

from datetime import datetime, timezone
import json
import os
from typing import Any, Dict, List, Optional
import uuid

import aiosqlite

from src.core.database import get_sqlite_db_path

MAX_VERSIONS_PER_IDEA = 5


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProposalV2Store:
    """Async SQLite repository for `novelty_proposals_v2`."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self._initialized = False

    async def ensure_tables(self) -> None:
        if self._initialized:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS novelty_proposals_v2 (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    idea_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    proposal_json TEXT NOT NULL,
                    provider TEXT,
                    model TEXT,
                    source TEXT NOT NULL,
                    edited_sections_json TEXT DEFAULT '[]',
                    evidence_snapshot_json TEXT DEFAULT '{}',
                    error_code TEXT,
                    error_message TEXT,
                    timings_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    UNIQUE(run_id, idea_id, version)
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_novelty_proposals_v2_ri ON novelty_proposals_v2(run_id, idea_id, version);"
            )
            await db.commit()
        self._initialized = True

    def _row_to_dict(self, r: aiosqlite.Row) -> Dict[str, Any]:
        return {
            "id": r["id"],
            "run_id": r["run_id"],
            "idea_id": r["idea_id"],
            "version": int(r["version"]),
            "status": r["status"],
            "proposal": json.loads(r["proposal_json"]),
            "provider": r["provider"],
            "model": r["model"],
            "source": r["source"],
            "edited_sections": json.loads(r["edited_sections_json"] or "[]"),
            "evidence_snapshot": json.loads(r["evidence_snapshot_json"] or "{}"),
            "error_code": r["error_code"],
            "error_message": r["error_message"],
            "timings": json.loads(r["timings_json"] or "{}"),
            "created_at": r["created_at"],
        }

    async def next_version(self, run_id: str, idea_id: str) -> int:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT MAX(version) FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ?",
                (run_id, idea_id),
            ) as cur:
                row = await cur.fetchone()
        return int(row[0] or 0) + 1

    async def insert_version(
        self,
        *,
        run_id: str,
        idea_id: str,
        version: Optional[int] = None,
        status: str,
        proposal: Dict[str, Any],
        provider: Optional[str],
        model: Optional[str],
        source: str = "generated",
        edited_sections: Optional[List[str]] = None,
        evidence_snapshot: Optional[Dict[str, Any]] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        timings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        await self.ensure_tables()
        pid = str(uuid.uuid4())
        now = _utc_iso()
        safe_err = (error_message or "")[:300] if error_message is not None else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            if version is None:
                async with db.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ?",
                    (run_id, idea_id),
                ) as cur:
                    ver = int((await cur.fetchone())[0])
            else:
                ver = version
            await db.execute(
                """
                INSERT INTO novelty_proposals_v2 (
                    id, run_id, idea_id, version, status, proposal_json, provider, model,
                    source, edited_sections_json, evidence_snapshot_json,
                    error_code, error_message, timings_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    pid,
                    run_id,
                    idea_id,
                    ver,
                    status,
                    json.dumps(proposal),
                    provider,
                    model,
                    source,
                    json.dumps(edited_sections or []),
                    json.dumps(evidence_snapshot or {}),
                    error_code,
                    safe_err,
                    json.dumps(timings or {}),
                    now,
                ),
            )
            # Prune oldest versions beyond MAX_VERSIONS_PER_IDEA
            async with db.execute(
                "SELECT id FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ? ORDER BY version DESC",
                (run_id, idea_id),
            ) as cur:
                all_ids = [row[0] for row in await cur.fetchall()]
            if len(all_ids) > MAX_VERSIONS_PER_IDEA:
                for old_id in all_ids[MAX_VERSIONS_PER_IDEA:]:
                    await db.execute("DELETE FROM novelty_proposals_v2 WHERE id = ?", (old_id,))
            await db.commit()

        rec = await self.get_version(run_id, idea_id, ver)
        return rec or {}

    async def update_version(
        self,
        run_id: str,
        idea_id: str,
        version: int,
        *,
        status: str,
        proposal: Dict[str, Any],
        evidence_snapshot: Optional[Dict[str, Any]] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        timings: Optional[Dict[str, Any]] = None,
    ) -> None:
        await self.ensure_tables()
        safe_err = (error_message or "")[:300] if error_message is not None else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE novelty_proposals_v2
                SET status = ?, proposal_json = ?, evidence_snapshot_json = ?,
                    error_code = ?, error_message = ?, timings_json = ?
                WHERE run_id = ? AND idea_id = ? AND version = ?;
                """,
                (
                    status,
                    json.dumps(proposal),
                    json.dumps(evidence_snapshot or {}),
                    error_code,
                    safe_err,
                    json.dumps(timings or {}),
                    run_id,
                    idea_id,
                    version,
                ),
            )
            await db.commit()

    async def get_version(self, run_id: str, idea_id: str, version: Optional[int] = None) -> Optional[Dict[str, Any]]:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            if version is None:
                cur = await db.execute(
                    "SELECT * FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ? ORDER BY version DESC LIMIT 1",
                    (run_id, idea_id),
                )
            else:
                cur = await db.execute(
                    "SELECT * FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ? AND version = ?",
                    (run_id, idea_id, int(version)),
                )
            r = await cur.fetchone()
            await cur.close()
        return self._row_to_dict(r) if r else None

    async def list_versions(self, run_id: str, idea_id: str) -> List[Dict[str, Any]]:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT version, created_at, source, status, model FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ? ORDER BY version DESC",
                (run_id, idea_id),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "version": int(r["version"]),
                "created_at": r["created_at"],
                "source": r["source"],
                "status": r["status"],
                "model": r["model"],
            }
            for r in rows
        ]

    async def delete_all_for_idea(self, run_id: str, idea_id: str) -> int:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "DELETE FROM novelty_proposals_v2 WHERE run_id = ? AND idea_id = ?",
                (run_id, idea_id),
            )
            await db.commit()
            return int(cur.rowcount or 0)
