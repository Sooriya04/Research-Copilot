"""
src/novelty/ideation/verify.py
File use: Strict deterministic in-code verification of generated ideas.
HARD rules (applied in order, dropped with reason code):
  (a) missing_fields / invalid_strategy
  (b) no_refs / no_valid_refs (invalid individual refs stripped first)
  (c) needs_two_papers for combination / contradiction strategies
  (d) no_verifiable_basis (quote substring OR >=90% ordered token subsequence; unverified ref keeps ref with quote=None)
  (e) duplicate (normalized title+summary token Jaccard >= 0.6)
  (f) strategy_cap (max ceil(count/2) per strategy)
SOFT warnings: abstract_only, word-limit overflow, novelty-claim phrases (strips standalone sentence).
Deterministic ranking:
  1. More verified refs
  2. More distinct papers among verified refs
  3. full_text over abstract_only
  4. More author-stated fields (limitations, novelty, results)
  5. Stable idea id
"""

import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from src.analysis.constants import FIELD_KEYS
from src.novelty.ideation.context import AnalysisCell, strip_citations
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
_AUTHOR_EXCERPT_FIELDS = frozenset({"author_limitations", "author_future_work", "author_conclusion"})
_VALID_FIELDS = frozenset(FIELD_KEYS) | _AUTHOR_EXCERPT_FIELDS
_AUTHOR_STATED_FIELDS = frozenset({"limitations", "novelty", "results"}) | _AUTHOR_EXCERPT_FIELDS
_NOVELTY_CLAIM_RE = re.compile(r"\b(?:novel|novelty|first to|unexplored|never been)\b", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _norm(text: Optional[str]) -> str:
    if not text:
        return ""
    cleaned = strip_citations(text)
    return re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()


def _tokens(text: Optional[str]) -> List[str]:
    n = _norm(text)
    return [t for t in n.split() if t]


def _quote_matches(quote: str, cell_text: str) -> bool:
    nq = _norm(quote)
    nc = _norm(cell_text)
    if not nq or not nc:
        return False
    if nq in nc:
        return True
    # Ordered token subsequence >= 90%
    q_toks = nq.split()
    c_toks = nc.split()
    if not q_toks or not c_toks:
        return False
    matched = 0
    pos = 0
    for qt in q_toks:
        while pos < len(c_toks) and c_toks[pos] != qt:
            pos += 1
        if pos < len(c_toks):
            matched += 1
            pos += 1
    return (matched / len(q_toks)) >= 0.9


def _trim_words_warn(text: Optional[str], max_words: int, field_label: str, warnings: List[str]) -> str:
    words = [w for w in (text or "").strip().split() if w]
    if len(words) > max_words:
        warnings.append(f"{field_label} trimmed to {max_words} words")
        return " ".join(words[:max_words])
    return " ".join(words)


def _check_novelty_claim(text: str, warnings: List[str]) -> str:
    if not text or not _NOVELTY_CLAIM_RE.search(text):
        return text
    if "contains novelty claim" not in warnings:
        warnings.append("contains novelty claim")
    sents = _SENTENCE_SPLIT_RE.split(text.strip())
    if len(sents) > 1:
        kept = [s for s in sents if not _NOVELTY_CLAIM_RE.search(s)]
        if kept:
            return " ".join(kept).strip()
    return text


def _parse_paper_index(raw: Any) -> Optional[int]:
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        m = _PAPER_LABEL_RE.match(raw.strip())
        if m:
            idx = int(m.group(1))
            return idx if idx >= 1 else None
    return None


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def verify_ideas(
    raw_ideas: List[Dict[str, Any]],
    cells_by_ref: Dict[Tuple[int, str], AnalysisCell],
    *,
    count: int = 8,
    allowed_strategies: Optional[List[str]] = None,
) -> Tuple[List[IdeaCard], List[DroppedIdea], List[str]]:
    """Verify, rank, dedupe, and strategy-cap raw ideas against actual analysis cells."""
    allowed = set(allowed_strategies) if allowed_strategies else set(VALID_STRATEGIES)
    cap_per_strategy = math.ceil(count / 2)

    candidates: List[Tuple[Tuple[int, int, int, int, str], IdeaCard, Set[str]]] = []
    dropped: List[DroppedIdea] = []

    for raw in raw_ideas:
        title_raw = str(raw.get("title") or "").strip()
        summary_raw = str(raw.get("summary") or "").strip()
        strategy_raw = str(raw.get("strategy") or "").strip().lower()

        # (a) missing title/summary or invalid strategy
        if not title_raw or not summary_raw:
            dropped.append(DroppedIdea(title=title_raw[:100] or "(untitled)", reason="missing_fields"))
            continue
        if strategy_raw not in allowed:
            dropped.append(DroppedIdea(title=title_raw[:100], reason="invalid_strategy"))
            continue

        item_warnings: List[str] = []
        if len(title_raw) > 100:
            item_warnings.append("title trimmed to 100 chars")
        title = title_raw[:100]

        # (b) refs must exist and point to non-skipped cells
        raw_refs = raw.get("refs")
        if not isinstance(raw_refs, list) or not raw_refs:
            dropped.append(DroppedIdea(title=title, reason="no_refs"))
            continue

        valid_refs: List[IdeaRef] = []
        ref_keys: List[str] = []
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
            q_str = " ".join(str(q_raw).strip().split()[:20]) if q_raw else None
            q_verified = False
            if q_str:
                if _quote_matches(q_str, cell.verify_text) or _quote_matches(q_str, f"{cell.summary} {cell.detail}"):
                    q_verified = True
                else:
                    q_str = None
                    q_verified = False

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

        distinct_papers = {rf.paper_id for rf in valid_refs}
        # (c) combination / contradiction need >= 2 distinct papers
        if strategy_raw in ("combination", "contradiction") and len(distinct_papers) < 2:
            dropped.append(DroppedIdea(title=title, reason="needs_two_papers"))
            continue

        # (d) at least 1 verified quote required
        verified_refs = [rf for rf in valid_refs if rf.quote_verified]
        if not verified_refs:
            dropped.append(DroppedIdea(title=title, reason="no_verifiable_basis"))
            continue

        if weakest == "abstract_only":
            item_warnings.append("abstract_only")

        summary = _check_novelty_claim(_trim_words_warn(summary_raw, 60, "summary", item_warnings), item_warnings)
        problem = _check_novelty_claim(_trim_words_warn(str(raw.get("problem") or ""), 25, "problem", item_warnings), item_warnings)
        mechanism = _check_novelty_claim(_trim_words_warn(str(raw.get("mechanism") or ""), 25, "mechanism", item_warnings), item_warnings)
        setting = _check_novelty_claim(_trim_words_warn(str(raw.get("setting") or ""), 25, "setting", item_warnings), item_warnings)
        rationale = _check_novelty_claim(_trim_words_warn(str(raw.get("rationale") or ""), 40, "rationale", item_warnings), item_warnings)
        risk = _trim_words_warn(str(raw.get("risk") or ""), 20, "risk", item_warnings)
        _check_novelty_claim(title, item_warnings)

        idea_id = make_idea_id(title, ref_keys)
        card = IdeaCard(
            id=idea_id,
            title=title,
            summary=summary,
            problem=problem,
            mechanism=mechanism,
            setting=setting,
            strategy=strategy_raw,  # type: ignore[arg-type]
            rationale=rationale,
            risk=risk,
            refs=valid_refs,
            evidence_level=weakest,
            warnings=item_warnings,
        )

        # Ranking key:
        # 1. more verified refs
        # 2. more distinct papers among verified refs
        # 3. full_text over abstract_only
        # 4. more author-stated fields (limitations/novelty/results)
        # 5. stable idea id
        author_stated_cnt = sum(1 for rf in verified_refs if rf.field in _AUTHOR_STATED_FIELDS)
        rank_key = (
            -len(verified_refs),
            -len({rf.paper_id for rf in verified_refs}),
            0 if weakest == "full_text" else 1,
            -author_stated_cnt,
            idea_id,
        )
        tok_set = set(_tokens(f"{title} {summary}"))
        candidates.append((rank_key, card, tok_set))

    candidates.sort(key=lambda item: item[0])

    # (e) duplicates & (f) strategy cap
    kept: List[IdeaCard] = []
    kept_tokens: List[Set[str]] = []
    strat_counts: Dict[str, int] = {}

    for _rk, card, tok_set in candidates:
        if any(_jaccard(tok_set, prev) >= 0.6 for prev in kept_tokens):
            dropped.append(DroppedIdea(title=card.title, reason="duplicate"))
            continue
        if strat_counts.get(card.strategy, 0) >= cap_per_strategy:
            dropped.append(DroppedIdea(title=card.title, reason="strategy_cap"))
            continue
        if len(kept) >= count:
            break
        kept.append(card)
        kept_tokens.append(tok_set)
        strat_counts[card.strategy] = strat_counts.get(card.strategy, 0) + 1

    global_warnings: List[str] = []
    if len(kept) < min(3, count) and dropped:
        global_warnings.append("Many ideas were dropped because they couldn't be verified against the notes")

    return kept, dropped, global_warnings
