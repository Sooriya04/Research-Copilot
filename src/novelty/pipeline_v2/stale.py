"""
src/novelty/pipeline_v2/stale.py
File use: Read-time stale detection and verdict-age checks for persisted ideas.
Never stored as a flag — always computed against current `paper_analyses` rows.
"""

from datetime import datetime, timezone
import hashlib
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.models import PaperAnalysisModel
from src.papers.identity import resolve_paper

VERDICT_OLD_DAYS = 30


def hash_analysis_cell(summary: Optional[str], detail: Optional[str]) -> str:
    raw = f"{(summary or '').strip()}|{(detail or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:16]


def build_refs_snapshot(
    refs: List[Dict[str, Any]],
    current_hashes: Dict[Tuple[str, str], str],
) -> Tuple[str, List[Dict[str, str]]]:
    snap: List[Dict[str, str]] = []
    seen = set()
    for r in refs:
        pid = str(r.get("paper_id") or "")
        fk = str(r.get("field") or "")
        if not pid or not fk or (pid, fk) in seen:
            continue
        seen.add((pid, fk))
        snap.append({
            "paper_id": pid,
            "field": fk,
            "cell_hash": current_hashes.get((pid, fk), ""),
        })
    snap.sort(key=lambda x: (x["paper_id"], x["field"]))
    fp_raw = "|".join(f"{x['paper_id']}:{x['field']}={x['cell_hash']}" for x in snap)
    fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:20]
    return fp, snap


async def compute_stale_and_age(
    db: AsyncSession,
    ideas: List[Dict[str, Any]],
    *,
    workspace_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Annotate each idea dict with stale, stale_reasons, verdict_age_days, and verdict_old."""
    if not ideas:
        return ideas

    ref_now = now or datetime.now(timezone.utc)
    all_pids = set()
    for it in ideas:
        for s in it.get("refs_snapshot") or []:
            if s.get("paper_id"):
                all_pids.add(str(s["paper_id"]))

    resolved_map: Dict[str, Optional[str]] = {}
    for pid in all_pids:
        res = await resolve_paper(db, pid, workspace_id=workspace_id)
        resolved_map[pid] = res.canonical_id if res is not None else None

    canonical_ids = list({cid for cid in resolved_map.values() if cid})
    live_rows: Dict[Tuple[str, str], PaperAnalysisModel] = {}
    if canonical_ids:
        rows = (
            await db.execute(
                select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id.in_(canonical_ids))
            )
        ).scalars().all()
        for r in rows:
            live_rows[(r.paper_id, r.field)] = r

    for it in ideas:
        reasons: List[Dict[str, str]] = []
        for s in it.get("refs_snapshot") or []:
            orig_pid = str(s.get("paper_id") or "")
            fk = str(s.get("field") or "")
            old_hash = str(s.get("cell_hash") or "")
            canon_pid = resolved_map.get(orig_pid)
            if canon_pid is None:
                reasons.append({"paper_id": orig_pid, "field": fk, "reason": "paper_removed"})
                continue
            row = live_rows.get((canon_pid, fk))
            if row is None or row.status != "done":
                reasons.append({"paper_id": orig_pid, "field": fk, "reason": "missing"})
                continue
            cur_hash = hash_analysis_cell(row.summary, row.detail)
            if cur_hash != old_hash:
                reasons.append({"paper_id": orig_pid, "field": fk, "reason": "changed"})

        it["stale"] = len(reasons) > 0
        it["stale_reasons"] = reasons

        age_days: Optional[int] = None
        verdict = it.get("verdict")
        searched_at = None
        if isinstance(verdict, dict):
            searched_at = (verdict.get("coverage") or {}).get("searched_at")
        if searched_at:
            try:
                dt = datetime.fromisoformat(str(searched_at).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_days = max(0, (ref_now - dt).days)
            except ValueError:
                age_days = None

        it["verdict_age_days"] = age_days
        it["verdict_old"] = bool(age_days is not None and age_days > VERDICT_OLD_DAYS)

    return ideas
