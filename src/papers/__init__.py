"""Paper identity normalization and cross-table resolution helpers."""

from src.papers.identity import (
    NormalizedId,
    ResolvedPaper,
    clear_resolve_cache,
    normalize_paper_id,
    resolve_paper,
)

__all__ = [
    "NormalizedId",
    "ResolvedPaper",
    "clear_resolve_cache",
    "normalize_paper_id",
    "resolve_paper",
]
