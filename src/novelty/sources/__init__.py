"""Prior-art search sources package (Semantic Scholar, OpenAlex, arXiv, Searqon)."""

from src.novelty.sources.arxiv import ArxivSource
from src.novelty.sources.base import MinIntervalLimiter, SearchSource, SourceCircuitBreaker
from src.novelty.sources.cache import NoveltySearchCache, make_search_cache_key
from src.novelty.sources.europe_pmc import EuropePmcSource
from src.novelty.sources.merge import merge_papers
from src.novelty.sources.openalex import OpenAlexSource, reconstruct_abstract
from src.novelty.sources.schemas import (
    SearchResult,
    SourceError,
    SourcePaper,
    SourceStatus,
    VALID_SOURCES,
    normalize_title,
)
from src.novelty.sources.searqon import SearqonSource
from src.novelty.sources.semantic_scholar import SemanticScholarSource
from src.novelty.sources.service import get_sources, get_sources_status, search_prior_art

__all__ = [
    "ArxivSource",
    "EuropePmcSource",
    "MinIntervalLimiter",
    "NoveltySearchCache",
    "OpenAlexSource",
    "SearchResult",
    "SearchSource",
    "SearqonSource",
    "SemanticScholarSource",
    "SourceCircuitBreaker",
    "SourceError",
    "SourcePaper",
    "SourceStatus",
    "VALID_SOURCES",
    "get_sources",
    "get_sources_status",
    "make_search_cache_key",
    "merge_papers",
    "normalize_title",
    "reconstruct_abstract",
    "search_prior_art",
]
