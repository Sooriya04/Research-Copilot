"""
Package: src/intelligence

What this package does:
Modular research intelligence domain services decomposed from monolithic controllers:
- claims: Claim extraction, evidence mapping, and factual verification services.
- reasoning: Multi-hop reasoning, hypothesis generation, and query orchestration services.
- semantic_graph: Semantic graph traversal, entity clustering, and concept mapping services.
- citations: Citation graphs, provenance tracking, and reference verification services.
"""

from src.intelligence.citations import CitationProvenanceService
from src.intelligence.claims import (
    ClaimReviewRequest,
    ClaimReviewResponse,
    ClaimVerificationService,
    QuoteVerifyRequest,
    QuoteVerifyResponse,
)
from src.intelligence.reasoning import (
    CritiqueRequest,
    CritiqueResponse,
    HypothesisItem,
    HypothesisRequest,
    HypothesisResponse,
    ReasoningService,
)
from src.intelligence.semantic_graph import (
    CompareMatrixItem,
    CompareRequest,
    CompareResearchGap,
    CompareResponse,
    CrossPaperGap,
    ExtractGapsRequest,
    ExtractGapsResponse,
    SemanticGraphService,
)

__all__ = [
    # Domain Services
    "CitationProvenanceService",
    "ClaimVerificationService",
    "ReasoningService",
    "SemanticGraphService",
    # Claims Models
    "ClaimReviewRequest",
    "ClaimReviewResponse",
    "QuoteVerifyRequest",
    "QuoteVerifyResponse",
    # Reasoning Models
    "CritiqueRequest",
    "CritiqueResponse",
    "HypothesisItem",
    "HypothesisRequest",
    "HypothesisResponse",
    # Semantic Graph Models
    "CompareMatrixItem",
    "CompareRequest",
    "CompareResearchGap",
    "CompareResponse",
    "CrossPaperGap",
    "ExtractGapsRequest",
    "ExtractGapsResponse",
]
