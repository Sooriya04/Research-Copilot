"""
Module: src/intelligence/claims.py

What this file does:
Provides domain services and Pydantic models for claim extraction, evidence mapping,
mechanical quote verification, and researcher audit sign-off workflows.

Classes:
- ClaimReviewRequest, ClaimReviewResponse: Data transfer schemas for reviewer audits.
- QuoteVerifyRequest, QuoteVerifyResponse: Data transfer schemas for mechanical text matching.
- ClaimVerificationService: Service orchestrating quote verification, review recording,
  and heuristic claim extraction with grounding status.
"""
import re
from typing import Any, Dict, List, Optional
from fastapi import HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.canonical_models import ExtractedClaim, VerificationStatus
from src.core.paper_repository import PaperRepository
from src.engines.claim_verifier import ClaimVerifier


class ClaimReviewRequest(BaseModel):
    claim_id: str
    paper_id: Optional[str] = None
    reviewer_status: str  # "approved" | "rejected" | "pending"
    note: Optional[str] = None
    reviewer: Optional[str] = "researcher"


class ClaimReviewResponse(BaseModel):
    status: str
    claim_id: str
    paper_id: Optional[str] = None
    reviewer_status: str
    note: Optional[str] = None
    reviewer: str
    updated_at: str


class QuoteVerifyRequest(BaseModel):
    excerpt: str
    page_text: Optional[str] = None
    page: Optional[int] = 1
    paper_id: Optional[str] = None


class QuoteVerifyResponse(BaseModel):
    mechanically_verified: bool
    confidence: float
    status: str
    page: Optional[int] = None
    matched_substring: Optional[str] = None
    notes: str


class ClaimVerificationService:
    """Service handling claim extraction, evidence mapping, and factual verification."""

    def __init__(self, claim_verifier: Optional[ClaimVerifier] = None):
        self.claim_verifier = claim_verifier or ClaimVerifier()

    async def verify_quote(
        self,
        req: QuoteVerifyRequest,
        db: AsyncSession,
    ) -> QuoteVerifyResponse:
        """
        Mechanically check an excerpt against page text with ligature/whitespace normalization.
        If page_text is omitted and paper_id is supplied, resolves paper sections from SQLite.
        """
        page_text = req.page_text or ""

        # If page_text was not directly supplied, fetch paper sections from DB
        if not page_text and req.paper_id:
            paper = await PaperRepository.get_by_canonical_id(db, req.paper_id)
            if paper:
                page_text = (paper.abstract or "") + "\n\n"
                for sec in getattr(paper, "sections", []):
                    page_text += f"{sec.title}\n{sec.content}\n\n"

        is_mech, cov, matched = self.claim_verifier.verify_excerpt_on_page(page_text, req.excerpt)

        status_val = "VERIFIED" if is_mech else ("INFERRED" if cov >= 0.85 else "UNVERIFIED")
        notes = (
            f"Mechanically verified verbatim quote on page {req.page or 1}."
            if is_mech
            else (
                f"Semantic token coverage ({int(cov * 100)}%) on page {req.page or 1}."
                if cov >= 0.85
                else "Quote not found in specified page text."
            )
        )

        return QuoteVerifyResponse(
            mechanically_verified=is_mech,
            confidence=cov,
            status=status_val,
            page=req.page,
            matched_substring=matched,
            notes=notes,
        )

    async def review_paper_claim(
        self,
        req: ClaimReviewRequest,
        db: AsyncSession,
    ) -> ClaimReviewResponse:
        """Submit a researcher sign-off decision (approved or rejected) for an extracted claim or quote."""
        if req.reviewer_status not in {"approved", "rejected", "pending"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="reviewer_status must be 'approved', 'rejected', or 'pending'",
            )

        review = await PaperRepository.record_claim_review(
            db=db,
            claim_id=req.claim_id,
            reviewer_status=req.reviewer_status,
            note=req.note,
            paper_id=req.paper_id,
            reviewer=req.reviewer or "researcher",
        )
        return ClaimReviewResponse(
            status="success",
            claim_id=review.claim_id,
            paper_id=review.paper_id,
            reviewer_status=review.reviewer_status,
            note=review.note,
            reviewer=review.reviewer or "researcher",
            updated_at=review.updated_at.isoformat() if review.updated_at else "",
        )

    async def list_claim_reviews(
        self,
        paper_id: Optional[str],
        claim_id: Optional[str],
        db: AsyncSession,
    ) -> List[Dict[str, Any]]:
        """List stored reviewer sign-off decisions from SQLite."""
        reviews = await PaperRepository.get_claim_reviews(
            db=db, paper_id=paper_id, claim_id=claim_id
        )
        return [
            {
                "id": r.id,
                "claim_id": r.claim_id,
                "paper_id": r.paper_id,
                "reviewer_status": r.reviewer_status,
                "note": r.note,
                "reviewer": r.reviewer,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in reviews
        ]

    def extract_and_verify_claims(
        self,
        corpus: str,
        canonical_p: Optional[Any] = None,
    ) -> List[ExtractedClaim]:
        """
        Extract scientific claims from a target corpus and verify verbatim quotes mechanically.
        Prefers pre-existing structured claims from canonical paper records if available.
        """
        if (
            canonical_p
            and getattr(canonical_p, "summary", None)
            and getattr(canonical_p.summary, "claims", None)
        ):
            return list(canonical_p.summary.claims)

        target_corpus = corpus or ""
        claims_list: List[ExtractedClaim] = []
        if target_corpus:
            sentences = [
                s.strip()
                for s in re.split(r"\. |\.\n", target_corpus)
                if len(s.strip()) > 20
            ]
            keywords = [
                "propose", "achiev", "outperform", "dataset", "introduc",
                "method", "state-of-the-art", "accuracy", "benchmark", "%",
                "demonstrat", "result", "train", "model", "evaluat", "find", "show"
            ]
            candidate_sentences = [s for s in sentences if any(k in s.lower() for k in keywords)]
            if not candidate_sentences:
                candidate_sentences = sentences[:5]

            for s in candidate_sentences[:5]:
                is_mech, cov, matched = self.claim_verifier.verify_excerpt_on_page(target_corpus, s)
                claims_list.append(
                    ExtractedClaim(
                        claim=s,
                        evidence=s,
                        page=1,
                        mechanically_verified=is_mech,
                        verification_status=(
                            VerificationStatus.VERIFIED if is_mech else VerificationStatus.INFERRED
                        ),
                        verification_notes=(
                            "Verbatim quote verified in paper text."
                            if is_mech
                            else "Semantic text grounding."
                        ),
                    )
                )

        return claims_list
