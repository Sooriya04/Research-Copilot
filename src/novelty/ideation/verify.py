"""
src/novelty/ideation/verify.py
File use: Strict in-code verification of generated ideas against actual P1..Pn analysis cells.
- Validates paper index and field key, verifies verbatim quotes (drops unverified quotes).
- Drops ideas with zero valid refs into `dropped` with explicit reason.
- Computes weakest evidence_level across refs and stable sha256 idea IDs.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from src.analysis.constants import FIELD_KEYS
from src.novelty.ideation.context import AnalysisCell
from src.novelty.ideation.schemas import (
    DroppedIdea,
    EvidenceLevel,
    IdeaCard,
    IdeaRef,
    StrategyKind,
    VALID_STRATEGIES,
    make_idea_id,
)

_PAPER_LABEL_RE = re.compile(r"^P?(\d+)$", re.IGNORECASE)
_VALID_FIELDS = frozenset(FIELD_KEYS)


def _norm(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _trim_words(text: Optional[str], max_words: int) -> str:
    words = [w for w in (text or "").strip().split() if w]
    return " ".join(words[:max_words])


def _parse_paper_index(raw: Any) -> Optional[int]:
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        m = _PAPER_LABEL_RE.match(raw.strip())
        if m:
            idx = int(m.group(1))
            return idx if idx >= 1 else None
    return None


def verify_ideas(
    raw_ideas: List[Dict[str, Any]],
    cells_by_ref: Dict[Tuple[int, str], AnalysisCell],
) -> Tuple[List[IdeaCard], List[DroppedIdea]]:
    """Verify raw LLM idea dicts against actual analysis cells."""
    cards: List[IdeaCard] = []
    dropped: List[DroppedIdea] = []
    seen_ids: set[str] = set()

    for raw in raw_ideas:
        title = str(raw.get("title") or "").strip()[:100]
        if not title:
            dropped.append(DroppedIdea(title="(untitled)", reason="missing_title"))
            continue

        raw_refs = raw.get("refs")
        if not isinstance(raw_refs, list) or not raw_refs:
            dropped.append(DroppedIdea(title=title, reason="no_refs"))
            continue

        valid_refs: List[IdeaRef] = []
        ref_keys: List[str] = []
        item_warnings: List[str] = []
        weakest: EvidenceLevel = "full_text"

        for r in raw_refs:
            if not isinstance(r, dict):
                continue
            p_idx = _parse_paper_index(r.get("paper") or r.get("paper_index"))
            field_key = str(r.get("field") or "").strip().lower()
            if p_idx is None or field_key not in _VALID_FIELDS:
                continue
            cell = cells_by_ref.get((p_idx, field_key))
            if cell is None:
                continue

            q_raw = r.get("quote")
            q_str = _trim_words(str(q_raw), 20) if q_raw else None
            q_verified = False
            if q_str:
                if _norm(q_str) and _norm(q_str) in _norm(cell.verify_text):
                    q_verified = True
                else:
                    q_str = None
                    q_verified = False
                    item_warnings.append(f"Dropped unverified quote for P{p_idx}:{field_key}")

            if cell.evidence_level != "full_text":
                weakest = "abstract_only"

            valid_refs.append(
                IdeaRef(
                    paper_id=cell.paper_id,
                    paper_title=cell.paper_title,
                    paper_index=p_idx,
                    field=field_key,
                    quote=q_str,
                    quote_verified=q_verified,
                )
            )
            ref_keys.append(f"{cell.paper_id}:{field_key}")

        if not valid_refs:
            dropped.append(DroppedIdea(title=title, reason="no_valid_refs"))
            continue

        idea_id = make_idea_id(title, ref_keys)
        if idea_id in seen_ids:
            dropped.append(DroppedIdea(title=title, reason="duplicate_idea"))
            continue
        seen_ids.add(idea_id)

        raw_strat = str(raw.get("strategy") or "gap_filling").strip().lower()
        strategy: StrategyKind = raw_strat if raw_strat in VALID_STRATEGIES else "gap_filling"  # type: ignore[assignment]

        cards.append(
            IdeaCard(
                id=idea_id,
                title=title,
                summary=_trim_words(str(raw.get("summary") or ""), 60),
                problem=_trim_words(str(raw.get("problem") or ""), 25),
                mechanism=_trim_words(str(raw.get("mechanism") or ""), 25),
                setting=_trim_words(str(raw.get("setting") or ""), 25),
                strategy=strategy,
                rationale=_trim_words(str(raw.get("rationale") or ""), 40),
                risk=_trim_words(str(raw.get("risk") or ""), 20),
                refs=valid_refs,
                evidence_level=weakest,
                warnings=item_warnings,
            )
        )

    return cards, dropped
