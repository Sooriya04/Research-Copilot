"""
src/novelty/ideation/context.py
File use: Builds token-budgeted P1..Pn Paper Analysis context for the single ideation LLM call.
- Skips empty cells and "Not stated in the paper."
- Keeps [p.N · Section] tags in prompt text; strips them only in verification copy.
- Picks richest compression level (1 full -> 2 truncated detail -> 3 summaries only) fitting ~55% of context window.
"""

from dataclasses import dataclass, field
import re
from typing import Dict, List, Optional, Tuple

from src.analysis.constants import FIELD_KEYS
from src.chat.budget import count_tokens, get_context_window

MAX_IDEATION_PAPERS = 8
AUTHOR_EXCERPT_FIELDS: Tuple[str, ...] = (
    "author_limitations",
    "author_future_work",
    "author_conclusion",
)
_CIT_TAG_RE = re.compile(r"\[p\.\d+(?:\s*·\s*[^\]]+)?\]")
_NOT_STATED_RE = re.compile(r"^\s*not\s+stated\s+in\s+the\s+paper\.?\s*$", re.IGNORECASE)


def strip_citations(text: str) -> str:
    return re.sub(r"\s+", " ", _CIT_TAG_RE.sub("", text or "")).strip()


def _truncate_words(text: str, max_words: int) -> str:
    words = [w for w in (text or "").strip().split() if w]
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def _is_empty_or_not_stated(summary: Optional[str], detail: Optional[str]) -> bool:
    s = (summary or "").strip()
    d = (detail or "").strip()
    if not s and not d:
        return True
    if s and _NOT_STATED_RE.match(s) and (not d or _NOT_STATED_RE.match(d)):
        return True
    return False


@dataclass
class AnalysisCell:
    paper_id: str
    paper_title: str
    paper_index: int
    field: str
    summary: str
    detail: str
    evidence_level: str
    verify_text: str


@dataclass
class PaperAnalysisInput:
    paper_id: str
    paper_title: str
    paper_index: int
    cells: Dict[str, AnalysisCell] = field(default_factory=dict)
    evidence_level: str = "abstract_only"
    analysis_state: str = "missing"
    stale: bool = False
    year: Optional[int] = None


@dataclass
class IdeationContext:
    prompt_text: str
    level: int
    prompt_tokens_est: int
    budget_tokens: int
    warnings: List[str] = field(default_factory=list)
    cells_by_ref: Dict[Tuple[int, str], AnalysisCell] = field(default_factory=dict)


def _render_level(papers: List[PaperAnalysisInput], level: int) -> str:
    blocks: List[str] = []
    for p in papers:
        year_tag = f" ({p.year})" if p.year else ""
        lines = [f"=== P{p.paper_index}: {p.paper_title}{year_tag} (evidence: {p.evidence_level}) ==="]
        for fk in FIELD_KEYS:
            cell = p.cells.get(fk)
            if cell is None:
                continue
            if level == 1:
                lines.append(f"[{fk}] summary: {cell.summary} | detail: {cell.detail}")
            elif level == 2:
                short_d = _truncate_words(cell.detail, 60)
                lines.append(f"[{fk}] summary: {cell.summary} | detail: {short_d}")
            else:
                lines.append(f"[{fk}] summary: {cell.summary}")
        # Preserve verbatim author excerpts at Levels 1-3 so summarized fields shrink first
        for ak in AUTHOR_EXCERPT_FIELDS:
            acell = p.cells.get(ak)
            if acell is None:
                continue
            text_val = acell.summary if level <= 3 else _truncate_words(acell.summary, 120)
            lines.append(f"[{ak}] {text_val}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def build_ideation_context(
    papers: List[PaperAnalysisInput],
    *,
    provider_id: str = "",
    model_name: str = "",
) -> IdeationContext:
    """Select the richest analysis level fitting within ~55% of the model context window."""
    if len(papers) > MAX_IDEATION_PAPERS:
        raise ValueError(f"At most {MAX_IDEATION_PAPERS} papers allowed for ideation (got {len(papers)}).")

    window = get_context_window(provider_id, model_name)
    budget = max(512, int(window * 0.55))

    cells_by_ref: Dict[Tuple[int, str], AnalysisCell] = {}
    for p in papers:
        for fk, cell in p.cells.items():
            cells_by_ref[(p.paper_index, fk)] = cell

    chosen_level = 4
    chosen_text = ""
    chosen_tokens = 0
    for lvl in (1, 2, 3, 4):
        rendered = _render_level(papers, lvl)
        toks = count_tokens(rendered)
        chosen_level = lvl
        chosen_text = rendered
        chosen_tokens = toks
        if toks <= budget:
            break

    warnings: List[str] = []
    if chosen_level == 2:
        warnings.append("Analysis context compressed to level 2 (details truncated to 60 words) to fit window.")
    elif chosen_level in (3, 4):
        warnings.append("Analysis context compressed to level 3 (summaries only) to fit window.")

    return IdeationContext(
        prompt_text=chosen_text,
        level=chosen_level,
        prompt_tokens_est=chosen_tokens,
        budget_tokens=budget,
        warnings=warnings,
        cells_by_ref=cells_by_ref,
    )
