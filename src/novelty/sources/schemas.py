"""
src/novelty/sources/schemas.py
File use: Unified schemas, typed SourceError, and ID/title normalization helpers for prior-art search sources.
- SourcePaper: Canonical result model returned by Semantic Scholar, OpenAlex, and Searqon.
- SourceStatus: Per-source execution status and latency summary.
- SearchResult: Aggregate response from search_prior_art.
- SourceError: Typed upstream error (code, message, retryable).
"""

import re
from typing import List, Literal, Optional
from pydantic import BaseModel, Field

from src.papers.identity import normalize_paper_id

SourceName = Literal["semantic_scholar", "openalex", "arxiv", "europe_pmc", "searqon"]
VALID_SOURCES: tuple[str, ...] = ("semantic_scholar", "openalex", "arxiv", "europe_pmc", "searqon")
PaperKind = Literal["paper", "web", "code"]
StatusKind = Literal["ok", "skipped", "disabled", "rate_limited", "circuit_open", "error"]

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ARXIV_VER_RE = re.compile(r"v\d+$", re.IGNORECASE)


def normalize_title(title: Optional[str]) -> str:
    """Lowercase alphanumeric title normalization for dedupe and exact-match checks."""
    if not title:
        return ""
    return _NON_ALNUM_RE.sub(" ", title.lower()).strip()


def normalize_doi(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    nid = normalize_paper_id(raw)
    if nid.kind == "doi" and nid.value:
        return nid.value.lower().strip()
    return None


def normalize_arxiv_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    nid = normalize_paper_id(raw)
    if nid.kind == "arxiv" and nid.value:
        return _ARXIV_VER_RE.sub("", nid.value.lower().strip())
    return None


def normalize_openalex_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    nid = normalize_paper_id(raw)
    if nid.kind == "openalex" and nid.value:
        val = nid.value.upper().strip()
        return val if val.startswith("W") else f"W{val}"
    s = raw.strip()
    if re.fullmatch(r"W\d+", s, re.IGNORECASE):
        return s.upper()
    return None


class SourcePaper(BaseModel):
    source: SourceName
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
    oa_urls: List[str] = Field(default_factory=list)
    citation_count: Optional[int] = None
    kind: PaperKind = "paper"
    query: str = ""
    rank: int = 1
    sources: List[str] = Field(default_factory=list)
    abstract_is_snippet: bool = False


class SourceStatus(BaseModel):
    name: str
    status: StatusKind = "ok"
    count: int = 0
    ms: float = 0.0
    cached: bool = False
    error: Optional[str] = None
    note: Optional[str] = None


class SearchResult(BaseModel):
    results: List[SourcePaper] = Field(default_factory=list)
    statuses: List[SourceStatus] = Field(default_factory=list)
    queries_run: int = 0
    total_raw: int = 0
    total_unique: int = 0
    elapsed_ms: float = 0.0


class SourceError(Exception):
    """Typed error raised by a SearchSource adapter."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        status_kind: StatusKind = "error",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_kind = status_kind
