"""
src/novelty/prior_art/schemas.py
File use: Pydantic models for the evidence-backed prior-art check pipeline.
- IdeaInput, Candidate, Judgement, ClosestPaper, CoverageSource, Coverage, Verdict.
"""

from typing import List, Literal, Optional
from pydantic import BaseModel, Field

PROMPT_VERSION = "v1"

OverlapDim = Literal["problem", "mechanism", "setting"]
JudgementLabel = Literal["same_idea", "partial_overlap", "background", "unrelated"]
JudgedOn = Literal["abstract", "title_only", "snippet"]
VerdictStatus = Literal["close_match", "partial_overlap", "no_close_match", "insufficient_search"]


class IdeaInput(BaseModel):
    id: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(..., min_length=1, max_length=1200)
    problem: Optional[str] = None
    mechanism: Optional[str] = None
    setting: Optional[str] = None


class Candidate(BaseModel):
    key: str
    source: str
    source_id: str
    title: str
    abstract: Optional[str] = None
    year: Optional[int] = None
    published_date: Optional[str] = None
    authors: List[str] = Field(default_factory=list)
    venue: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    openalex_id: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    citation_count: Optional[int] = None
    kind: str = "paper"
    sources: List[str] = Field(default_factory=list)
    abstract_is_snippet: bool = False
    recent: bool = False
    best_rank: int = 1
    prefilter_score: float = 0.0
    judged_on: JudgedOn = "title_only"


class Judgement(BaseModel):
    key: str
    label: JudgementLabel = "unrelated"
    overlaps: List[OverlapDim] = Field(default_factory=list)
    quote: Optional[str] = None
    quote_verified: bool = False
    differs: str = ""
    reason: str = ""
    judged_on: JudgedOn = "title_only"


class ClosestPaper(BaseModel):
    title: str
    year: Optional[int] = None
    authors: List[str] = Field(default_factory=list)
    venue: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    citation_count: Optional[int] = None
    sources: List[str] = Field(default_factory=list)
    label: JudgementLabel
    overlaps: List[OverlapDim] = Field(default_factory=list)
    quote: Optional[str] = None
    quote_verified: bool = False
    differs: str = ""
    recent: bool = False
    judged_on: JudgedOn = "title_only"


class CoverageSource(BaseModel):
    name: str
    status: str
    count: int = 0


class Coverage(BaseModel):
    queries: List[str] = Field(default_factory=list)
    sources: List[CoverageSource] = Field(default_factory=list)
    papers_searched: int = 0
    candidates_judged: int = 0
    candidates_without_abstract: int = 0
    recent_window_months: int = 12
    recent_papers_seen: int = 0
    searched_at: str = ""
    caveats: List[str] = Field(default_factory=list)


class Verdict(BaseModel):
    status: VerdictStatus
    closest: List[ClosestPaper] = Field(default_factory=list)
    summary: str
    coverage: Coverage
