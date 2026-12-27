"""
src/novelty/pipeline_v2/store.py
File use: SQLite persistence for `novelty_runs` and `novelty_ideas` (Task 4 of 8).
Never touches the old `novelty_proposals` or `graph_novelty_cache` tables.
"""

from datetime import datetime, timezone
import json
import os
from typing import Any, Dict, List, Optional

import aiosqlite

from src.core.database import get_sqlite_db_path
from src.core.logger import logger

VERDICT_RANK_ORDER: Dict[Optional[str], int] = {
    "no_close_match": 0,
    "insufficient_search": 1,
    "partial_overlap": 2,
    "close_match": 3,
    None: 4,
}


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def rank_key_for_idea(verdict_status: Optional[str], ideation_rank: int) -> tuple[int, int]:
    """Deterministic order: no_close_match -> insufficient_search -> partial_overlap -> close_match -> null(failed/skipped), then ideation rank."""
    return (VERDICT_RANK_ORDER.get(verdict_status, 4), int(ideation_rank))


class NoveltyRunStore:
    """Async SQLite repository for `novelty_runs` and `novelty_ideas`."""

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
                CREATE TABLE IF NOT EXISTS novelty_runs (
                    id TEXT PRIMARY KEY,
                    workspace_id TEXT,
                    paper_ids_json TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    error_code TEXT,
                    error_message TEXT,
                    warnings_json TEXT DEFAULT '[]',
                    timings_json TEXT DEFAULT '{}',
                    ideation_cached INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS novelty_ideas (
                    run_id TEXT NOT NULL,
                    id TEXT NOT NULL,
                    workspace_id TEXT,
                    position INTEGER NOT NULL,
                    card_json TEXT NOT NULL,
                    check_status TEXT NOT NULL,
                    verdict_status TEXT,
                    verdict_json TEXT,
                    check_error_code TEXT,
                    check_error_message TEXT,
                    refs_fingerprint TEXT NOT NULL,
                    refs_snapshot_json TEXT NOT NULL,
                    user_note TEXT,
                    deleted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, id)
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_novelty_ideas_ws_created ON novelty_ideas(workspace_id, created_at);"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_novelty_ideas_run_pos ON novelty_ideas(run_id, position);"
            )
            await db.commit()
        self._initialized = True

    async def create_run(
        self,
        *,
        run_id: str,
        workspace_id: Optional[str],
        paper_ids: List[str],
        params: Dict[str, Any],
    ) -> None:
        await self.ensure_tables()
        now = utc_iso()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO novelty_runs
                    (id, workspace_id, paper_ids_json, params_json, status, created_at)
                VALUES (?, ?, ?, ?, 'running', ?);
                """,
                (run_id, workspace_id, json.dumps(paper_ids), json.dumps(params), now),
            )
            await db.commit()

    async def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        warnings: Optional[List[str]] = None,
        timings: Optional[Dict[str, Any]] = None,
        ideation_cached: bool = False,
    ) -> None:
        await self.ensure_tables()
        now = utc_iso()
        safe_err = (error_message or "")[:300] if error_message is not None else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE novelty_runs
                SET status = ?, error_code = ?, error_message = ?,
                    warnings_json = ?, timings_json = ?, ideation_cached = ?, finished_at = ?
                WHERE id = ?;
                """,
                (
                    status,
                    error_code,
                    safe_err,
                    json.dumps(warnings or []),
                    json.dumps(timings or {}),
                    1 if ideation_cached else 0,
                    now,
                    run_id,
                ),
            )
            await db.commit()

    async def save_ideas_pending(
        self,
        run_id: str,
        workspace_id: Optional[str],
        entries: List[Dict[str, Any]],
        *,
        initial_check_status: str = "pending",
    ) -> None:
        await self.ensure_tables()
        now = utc_iso()
        async with aiosqlite.connect(self.db_path) as db:
            for pos, e in enumerate(entries):
                await db.execute(
                    """
                    INSERT OR REPLACE INTO novelty_ideas (
                        run_id, id, workspace_id, position, card_json, check_status,
                        refs_fingerprint, refs_snapshot_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        run_id,
                        e["id"],
                        workspace_id,
                        pos,
                        json.dumps(e["card"]),
                        initial_check_status,
                        e["refs_fingerprint"],
                        json.dumps(e["refs_snapshot"]),
                        now,
                        now,
                    ),
                )
            await db.commit()

    async def update_idea_check(
        self,
        run_id: str,
        idea_id: str,
        *,
        check_status: str,
        verdict_status: Optional[str] = None,
        verdict: Optional[Dict[str, Any]] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> None:
        await self.ensure_tables()
        now = utc_iso()
        safe_err = (error_message or "")[:300] if error_message is not None else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE novelty_ideas
                SET check_status = ?, verdict_status = ?, verdict_json = ?,
                    check_error_code = ?, check_error_message = ?, updated_at = ?
                WHERE run_id = ? AND id = ?;
                """,
                (
                    check_status,
                    verdict_status,
                    json.dumps(verdict) if verdict is not None else None,
                    error_code,
                    safe_err,
                    now,
                    run_id,
                    idea_id,
                ),
            )
            await db.commit()

    async def rerank_run(self, run_id: str) -> List[Dict[str, Any]]:
        """Recompute and persist `position` order for all non-deleted ideas in `run_id`."""
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, position, verdict_status FROM novelty_ideas WHERE run_id = ? AND deleted_at IS NULL ORDER BY position ASC",
                (run_id,),
            ) as cur:
                rows = await cur.fetchall()
            ordered = sorted(rows, key=lambda r: rank_key_for_idea(r["verdict_status"], r["position"]))
            for new_pos, r in enumerate(ordered):
                await db.execute(
                    "UPDATE novelty_ideas SET position = ?, updated_at = ? WHERE run_id = ? AND id = ?",
                    (new_pos, utc_iso(), run_id, r["id"]),
                )
            await db.commit()
        return [{"id": r["id"], "position": i} for i, r in enumerate(ordered)]

    def _row_to_idea_dict(self, r: aiosqlite.Row) -> Dict[str, Any]:
        return {
            "run_id": r["run_id"],
            "id": r["id"],
            "workspace_id": r["workspace_id"],
            "position": r["position"],
            "card": json.loads(r["card_json"]),
            "check_status": r["check_status"],
            "verdict_status": r["verdict_status"],
            "verdict": json.loads(r["verdict_json"]) if r["verdict_json"] else None,
            "check_error_code": r["check_error_code"],
            "check_error_message": r["check_error_message"],
            "refs_fingerprint": r["refs_fingerprint"],
            "refs_snapshot": json.loads(r["refs_snapshot_json"] or "[]"),
            "user_note": r["user_note"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    async def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM novelty_runs WHERE id = ?", (run_id,)) as cur:
                rr = await cur.fetchone()
            if not rr:
                return None
            async with db.execute(
                "SELECT * FROM novelty_ideas WHERE run_id = ? AND deleted_at IS NULL ORDER BY position ASC",
                (run_id,),
            ) as cur:
                idea_rows = await cur.fetchall()
        ideas = [self._row_to_idea_dict(ir) for ir in idea_rows]
        ideas.sort(key=lambda it: rank_key_for_idea(it["verdict_status"], it["position"]))
        return {
            "id": rr["id"],
            "workspace_id": rr["workspace_id"],
            "paper_ids": json.loads(rr["paper_ids_json"] or "[]"),
            "params": json.loads(rr["params_json"] or "{}"),
            "status": rr["status"],
            "error_code": rr["error_code"],
            "error_message": rr["error_message"],
            "warnings": json.loads(rr["warnings_json"] or "[]"),
            "timings": json.loads(rr["timings_json"] or "{}"),
            "ideation_cached": bool(rr["ideation_cached"]),
            "created_at": rr["created_at"],
            "finished_at": rr["finished_at"],
            "ideas": ideas,
        }

    async def list_runs(
        self,
        *,
        workspace_id: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        await self.ensure_tables()
        q = "SELECT * FROM novelty_runs"
        params: List[Any] = []
        if workspace_id:
            q += " WHERE workspace_id = ?"
            params.append(workspace_id)
        q += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])

        out: List[Dict[str, Any]] = []
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(q, params) as cur:
                runs = await cur.fetchall()
            counts_by_run: Dict[str, Dict[str, int]] = {}
            total_by_run: Dict[str, int] = {}
            if runs:
                rids = [rr["id"] for rr in runs]
                ph = ",".join("?" for _ in rids)
                async with db.execute(
                    f"SELECT run_id, verdict_status, COUNT(*) FROM novelty_ideas WHERE run_id IN ({ph}) AND deleted_at IS NULL GROUP BY run_id, verdict_status",
                    rids,
                ) as icur:
                    for rid, vstatus, cnt in await icur.fetchall():
                        key = vstatus or "unchecked"
                        counts_by_run.setdefault(rid, {})[key] = int(cnt)
                        total_by_run[rid] = total_by_run.get(rid, 0) + int(cnt)
            for rr in runs:
                pids = json.loads(rr["paper_ids_json"] or "[]")
                out.append({
                    "id": rr["id"],
                    "workspace_id": rr["workspace_id"],
                    "created_at": rr["created_at"],
                    "finished_at": rr["finished_at"],
                    "status": rr["status"],
                    "paper_count": len(pids),
                    "paper_ids": pids,
                    "ideas_count": total_by_run.get(rr["id"], 0),
                    "verdict_counts": counts_by_run.get(rr["id"], {}),
                    "params": json.loads(rr["params_json"] or "{}"),
                })
        return out

    async def list_ideas(
        self,
        *,
        workspace_id: Optional[str] = None,
        verdict: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        await self.ensure_tables()
        q = "SELECT * FROM novelty_ideas WHERE deleted_at IS NULL"
        params: List[Any] = []
        if workspace_id:
            q += " AND workspace_id = ?"
            params.append(workspace_id)
        if verdict:
            q += " AND verdict_status = ?"
            params.append(verdict)
        q += " ORDER BY updated_at DESC LIMIT ?"
        params.append(int(limit))
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(q, params) as cur:
                rows = await cur.fetchall()
        return [self._row_to_idea_dict(r) for r in rows]

    async def get_idea(self, run_id: str, idea_id: str) -> Optional[Dict[str, Any]]:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM novelty_ideas WHERE run_id = ? AND id = ? AND deleted_at IS NULL",
                (run_id, idea_id),
            ) as cur:
                r = await cur.fetchone()
        return self._row_to_idea_dict(r) if r else None

    async def soft_delete_idea(self, run_id: str, idea_id: str) -> bool:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE novelty_ideas SET deleted_at = ?, updated_at = ? WHERE run_id = ? AND id = ? AND deleted_at IS NULL",
                (utc_iso(), utc_iso(), run_id, idea_id),
            )
            await db.commit()
            return int(cur.rowcount or 0) > 0

    async def delete_run(self, run_id: str) -> bool:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM novelty_ideas WHERE run_id = ?", (run_id,))
            cur = await db.execute("DELETE FROM novelty_runs WHERE id = ?", (run_id,))
            await db.commit()
            return int(cur.rowcount or 0) > 0

    async def patch_idea_note(self, run_id: str, idea_id: str, user_note: str) -> bool:
        await self.ensure_tables()
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                "UPDATE novelty_ideas SET user_note = ?, updated_at = ? WHERE run_id = ? AND id = ? AND deleted_at IS NULL",
                (user_note[:2000], utc_iso(), run_id, idea_id),
            )
            await db.commit()
            return int(cur.rowcount or 0) > 0

    async def recover_orphaned_runs(self) -> int:
        """Startup guard: mark any run left in 'running' state as 'cancelled' (error_code='interrupted')."""
        try:
            await self.ensure_tables()
            now = utc_iso()
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    """
                    UPDATE novelty_runs
                    SET status = 'cancelled', error_code = 'interrupted',
                        error_message = 'Run interrupted by server restart.', finished_at = ?
                    WHERE status = 'running';
                    """,
                    (now,),
                )
                await db.commit()
                n = int(cur.rowcount or 0)
                if n:
                    logger.info("[NoveltyV2] Recovered %d orphaned running run(s) as cancelled/interrupted", n)
                return n
        except Exception as exc:
            logger.warning("[NoveltyV2] Orphan guard skipped (%s)", type(exc).__name__)
            return 0
