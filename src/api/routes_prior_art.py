"""
src/api/routes_prior_art.py
File use: FastAPI endpoints for prior-art search across Semantic Scholar, OpenAlex, and Searqon.
- POST /api/v1/novelty/prior-art/search: Multi-source deduped search (never 500 for upstream errors).
- GET /api/v1/novelty/prior-art/sources: Safe source configuration and circuit breaker status (never leaks API keys).
"""

from typing import List, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator

from src.novelty.sources import VALID_SOURCES, get_sources_status, search_prior_art

router = APIRouter(prefix="/api/v1/novelty/prior-art", tags=["Prior-Art Search"])


class PriorArtSearchRequest(BaseModel):
    query: Optional[str] = None
    queries: Optional[List[str]] = Field(default=None, max_length=8)
    sources: Optional[List[str]] = None
    limit_per_source: int = Field(default=10, ge=1, le=25)
    year_from: Optional[int] = Field(default=None, ge=1900, le=2100)
    recent_months: Optional[int] = Field(default=None, ge=1, le=60)
    exclude_ids: Optional[List[str]] = None

    @model_validator(mode="after")
    def _validate_queries_and_sources(self) -> "PriorArtSearchRequest":
        combined: List[str] = []
        if self.query and self.query.strip():
            combined.append(self.query.strip())
        if self.queries:
            combined.extend(q.strip() for q in self.queries if q and q.strip())
        if not combined:
            raise ValueError("Provide a non-empty 'query' or 'queries' list.")
        if self.sources is not None:
            unknown = [s for s in self.sources if (s or "").strip().lower() not in VALID_SOURCES]
            if unknown:
                raise ValueError(f"Unknown source(s): {', '.join(unknown)}. Valid: {', '.join(VALID_SOURCES)}")
        return self


@router.post("/search")
async def search_prior_art_endpoint(req: PriorArtSearchRequest):
    """Run multi-source prior-art search with caching, rate limiting, and deduplication."""
    raw_queries: List[str] = []
    if req.query and req.query.strip():
        raw_queries.append(req.query.strip())
    if req.queries:
        raw_queries.extend(req.queries)

    result = await search_prior_art(
        raw_queries,
        source_names=req.sources,
        limit_per_source=req.limit_per_source,
        year_from=req.year_from,
        recent_months=req.recent_months,
        exclude_ids=req.exclude_ids,
    )
    return {
        "results": [p.model_dump() for p in result.results],
        "sources": [s.model_dump() for s in result.statuses],
        "queries_run": result.queries_run,
        "total_raw": result.total_raw,
        "total_unique": result.total_unique,
        "elapsed_ms": result.elapsed_ms,
    }


@router.get("/sources")
async def list_prior_art_sources_endpoint():
    """List prior-art search sources, configured/enabled flags, and circuit breaker state (no keys)."""
    return {"sources": get_sources_status()}
