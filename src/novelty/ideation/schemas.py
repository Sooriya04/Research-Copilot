"""
src/novelty/ideation/schemas.py
File use: Pydantic models for Paper-Analysis-grounded Idea Generation (Task 3 of 8).
- IdeaRef: Reference to a specific (paper, field) analysis cell with optional verbatim quote.
- IdeaCard: Verified idea card convertible to prior_art.IdeaInput via to_idea_input().
- IdeationResult: Full output with ideas, dropped items, paper statuses, warnings, params, timings.
"""

import hashlib
import re
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field

from src.novelty.prior_art.schemas import IdeaInput

StrategyKind = Literal["gap_filling", "combination", "contradiction", "extension"]
VALID_STRATEGIES: tuple[str, ...] = ("gap_filling", "combination", "contradiction", "extension")
EvidenceLevel = Literal["full_text", "abstract_only"]
AnalysisState = Literal["ready", "generated", "abstract_only", "missing", "failed"]
PROMPT_VERSION = "v1"


def make_idea_id(title: str, ref_keys: List[str]) -> str:
    norm_title = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    raw = f"{norm_title}|{'|'.join(sorted(ref_keys))}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"idea-{digest}"


class IdeaRef(BaseModel):
    paper_id: str
    paper_title: str
    paper_index: int = Field(..., ge=1)
    field: str
    quote: Optional[str] = None
    quote_verified: bool = False


class IdeaCard(BaseModel):
    id: str
    title: str = Field(..., max_length=100)
    summary: str
    problem: str = ""
    mechanism: str = ""
    setting: str = ""
    strategy: StrategyKind = "gap_filling"
    rationale: str = ""
    risk: str = ""
    refs: List[IdeaRef] = Field(default_factory=list)
    evidence_level: EvidenceLevel = "abstract_only"
    warnings: List[str] = Field(default_factory=list)

    def to_idea_input(self) -> IdeaInput:
        """Convert this verified IdeaCard into prior_art.IdeaInput."""
        return IdeaInput(
            id=self.id,
            title=self.title[:200],
            summary=self.summary[:1200],
            problem=self.problem or None,
            mechanism=self.mechanism or None,
            setting=self.setting or None,
        )


class DroppedIdea(BaseModel):
    title: str
    reason: str


class PaperInputStatus(BaseModel):
    paper_id: str
    paper_title: str
    paper_index: int = Field(..., ge=1)
    analysis_state: AnalysisState = "missing"
    stale: bool = False


class IdeationResult(BaseModel):
    ideas: List[IdeaCard] = Field(default_factory=list)
    dropped: List[DroppedIdea] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    papers: List[PaperInputStatus] = Field(default_factory=list)
    params: Dict[str, Any] = Field(default_factory=dict)
    timings: Dict[str, Any] = Field(default_factory=dict)
    cached: bool = False
