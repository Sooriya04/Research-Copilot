"""
Module: src/api/routes_intelligence.py

What this file does:
Thin API controller exposing HTTP endpoints for Research Intelligence, including:
- Multi-paper side-by-side comparison matrices (/papers/compare)
- Research gap extraction and verification (/papers/extract-gaps)
- Structured paper critique and rubric synthesis (/papers/critique, /papers/synthesis/{identifier})
- Testable scientific hypothesis generation (/hypothesis/generate)
- Verified quote checks and reviewer audit sign-offs (/papers/claims/*)

All business logic, multi-hop reasoning, semantic graph traversals, and citation provenance
tracking are delegated to domain services under src/intelligence/.
"""
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_db

# Re-export all domain models from src.intelligence for backward compatibility
from src.intelligence import (
    CitationProvenanceService,
    ClaimReviewRequest,
    ClaimReviewResponse,
    ClaimVerificationService,
    CompareMatrixItem,
    CompareRequest,
    CompareResearchGap,
    CompareResponse,
    CritiqueRequest,
    CritiqueResponse,
    CrossPaperGap,
    ExtractGapsRequest,
    ExtractGapsResponse,
    HypothesisItem,
    HypothesisRequest,
    HypothesisResponse,
    QuoteVerifyRequest,
    QuoteVerifyResponse,
    ReasoningService,
    SemanticGraphService,
)

__all__ = [
    "router",
    "compare_papers",
    "extract_paper_gaps",
    "critique_paper",
    "get_paper_synthesis",
    "generate_hypotheses",
    "review_paper_claim",
    "list_claim_reviews",
    "verify_quote",
    "CompareRequest",
    "CompareResponse",
    "CompareMatrixItem",
    "CompareResearchGap",
    "CrossPaperGap",
    "ExtractGapsRequest",
    "ExtractGapsResponse",
    "CritiqueRequest",
    "CritiqueResponse",
    "HypothesisRequest",
    "HypothesisItem",
    "HypothesisResponse",
    "ClaimReviewRequest",
    "ClaimReviewResponse",
    "QuoteVerifyRequest",
    "QuoteVerifyResponse",
]

router = APIRouter(prefix="/api/v1", tags=["Research Intelligence & Comparison"])

# Domain service instances
citation_service = CitationProvenanceService()
claim_service = ClaimVerificationService()
semantic_graph_service = SemanticGraphService(citation_service=citation_service)
reasoning_service = ReasoningService(
    claim_service=claim_service,
    citation_service=citation_service,
)

# Shared legacy references for module-level compatibility
resolver = semantic_graph_service.resolver
rubric_evaluator = semantic_graph_service.rubric_evaluator
rank_engine = semantic_graph_service.rank_engine
gap_extractor = semantic_graph_service.gap_extractor
active_cache = semantic_graph_service.active_cache
novelty_engine = reasoning_service.novelty_engine
claim_verifier_instance = claim_service.claim_verifier

# In-memory comparison matrix cache reference
_COMPARE_MATRIX_CACHE = semantic_graph_service.in_memory_cache
_COMPARE_MATRIX_TTL = SemanticGraphService.COMPARE_MATRIX_TTL


# ============================================================================
# Multi-Paper Comparison & Semantic Gap Matrix Endpoints
# ============================================================================

@router.post("/papers/compare", response_model=CompareResponse)
async def compare_papers(
    req: CompareRequest,
    db: AsyncSession = Depends(get_db),
) -> CompareResponse:
    """Compare multiple scientific papers side-by-side on methodology, code, compute, and verified research gaps."""
    return await semantic_graph_service.compare_papers(req=req, db=db)


@router.post("/papers/extract-gaps", response_model=ExtractGapsResponse)
async def extract_paper_gaps(
    req: ExtractGapsRequest,
    db: AsyncSession = Depends(get_db),
) -> ExtractGapsResponse:
    """Extract or force-refresh research gaps for a specific paper and persist them to SQLite."""
    return await semantic_graph_service.extract_paper_gaps(req=req, db=db)


# ============================================================================
# Paper Critique & Structured Rubric Synthesis Endpoints
# ============================================================================

@router.post("/papers/critique", response_model=CritiqueResponse)
async def critique_paper(
    req: CritiqueRequest,
    db: AsyncSession = Depends(get_db),
) -> CritiqueResponse:
    """Generate or retrieve from SQLite an evidence-based research critique with strengths, limitations, follow-up questions, rubric items, PaperRank scores, and extracted verified claims."""
    return await reasoning_service.critique_paper(req=req, db=db)


@router.get("/papers/synthesis/{identifier:path}", response_model=CritiqueResponse)
async def get_paper_synthesis(
    identifier: str,
    db: AsyncSession = Depends(get_db),
) -> CritiqueResponse:
    """Retrieve persisted paper synthesis directly from SQLite by identifier or arXiv ID."""
    return await reasoning_service.get_paper_synthesis(identifier=identifier, db=db)


# ============================================================================
# Novelty Hypothesis Generation Endpoints
# ============================================================================

@router.post("/hypothesis/generate", response_model=HypothesisResponse)
async def generate_hypotheses(
    req: HypothesisRequest,
) -> HypothesisResponse:
    """Identify research gaps from literature and generate testable novel hypotheses using GraphNoveltyEngine."""
    return await reasoning_service.generate_hypotheses(req=req)


# ============================================================================
# Claim Extraction, Verification & Researcher Audit Sign-off Endpoints
# ============================================================================

@router.post("/papers/claims/review", response_model=ClaimReviewResponse)
async def review_paper_claim(
    req: ClaimReviewRequest,
    db: AsyncSession = Depends(get_db),
) -> ClaimReviewResponse:
    """Submit a researcher sign-off decision (approved or rejected) for an extracted claim or quote."""
    return await claim_service.review_paper_claim(req=req, db=db)


@router.get("/papers/claims/reviews")
async def list_claim_reviews(
    paper_id: Optional[str] = None,
    claim_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List stored reviewer sign-off decisions."""
    return await claim_service.list_claim_reviews(paper_id=paper_id, claim_id=claim_id, db=db)


@router.post("/papers/claims/verify-quote", response_model=QuoteVerifyResponse)
async def verify_quote(
    req: QuoteVerifyRequest,
    db: AsyncSession = Depends(get_db),
) -> QuoteVerifyResponse:
    """Mechanically check an excerpt against page text layer with ligature/whitespace normalization."""
    return await claim_service.verify_quote(req=req, db=db)
