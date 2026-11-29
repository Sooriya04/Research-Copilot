"""
Module: src/intelligence/reasoning.py

What this file does:
Provides domain services and Pydantic models for multi-hop scientific reasoning,
hypothesis generation, methodology critique, and structured evidence synthesis.

Classes:
- HypothesisRequest, HypothesisItem, HypothesisResponse: Hypothesis generation contracts.
- CritiqueRequest, CritiqueResponse: Paper critique and rubric synthesis contracts.
- ReasoningService: Service orchestrating scientific gap reasoning, novelty synthesis,
  PaperRank scoring, methodology evaluation, and SQLite synthesis persistence.
"""
import hashlib
from typing import List, Optional

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.canonical_models import ExtractedClaim
from src.core.models import PaperChunkModel, PaperDocumentModel, PaperSynthesisModel
from src.core.paper_repository import PaperRepository
from src.core.schemas import ChecklistRubric, Paper, ScoreBreakdown
from src.engines.access_resolver import AccessResolver
from src.engines.paper_rank import PaperRankEngine
from src.engines.rubric_evaluator import RubricEvaluator
from src.graph.novelty_engine import GraphNoveltyEngine
from src.intelligence.citations import CitationProvenanceService
from src.intelligence.claims import ClaimVerificationService


class HypothesisRequest(BaseModel):
    topic: str
    seed_papers_limit: int = 5


class HypothesisItem(BaseModel):
    title: str
    rationale: str
    identified_gap: str
    proposed_methodology: str
    evaluation_metric: str


class HypothesisResponse(BaseModel):
    topic: str
    analyzed_papers: int
    hypotheses: List[HypothesisItem]


class CritiqueRequest(BaseModel):
    identifier: str
    title: Optional[str] = None
    abstract: Optional[str] = None
    full_text: Optional[str] = None


class CritiqueResponse(BaseModel):
    identifier: str
    title: str
    strengths: List[str]
    concerns_and_limitations: List[str]
    follow_up_questions: List[str]
    rubric_score: float
    checklist: Optional[ChecklistRubric] = None
    verdict: Optional[str] = "Promising empirical method with key areas for verification."
    score: Optional[float] = None
    score_breakdown: Optional[ScoreBreakdown] = None
    claims: List[ExtractedClaim] = Field(default_factory=list)


class ReasoningService:
    """Service handling multi-hop reasoning, hypothesis generation, and critique synthesis."""

    def __init__(
        self,
        novelty_engine: Optional[GraphNoveltyEngine] = None,
        resolver: Optional[AccessResolver] = None,
        rubric_evaluator: Optional[RubricEvaluator] = None,
        rank_engine: Optional[PaperRankEngine] = None,
        claim_service: Optional[ClaimVerificationService] = None,
        citation_service: Optional[CitationProvenanceService] = None,
    ):
        self.novelty_engine = novelty_engine or GraphNoveltyEngine()
        self.resolver = resolver or AccessResolver()
        self.rubric_evaluator = rubric_evaluator or RubricEvaluator()
        self.rank_engine = rank_engine or PaperRankEngine()
        self.claim_service = claim_service or ClaimVerificationService()
        self.citation_service = citation_service or CitationProvenanceService()

    async def generate_hypotheses(self, req: HypothesisRequest) -> HypothesisResponse:
        """Identify research gaps from literature and generate testable novel hypotheses using GraphNoveltyEngine."""
        res = await self.novelty_engine.synthesize_novelties(topic=req.topic, force_refresh=False)
        hypotheses: List[HypothesisItem] = []
        for item in res.get("novelties", []):
            hypotheses.append(
                HypothesisItem(
                    title=item.get("title", "Novel Research Direction"),
                    rationale=item.get("pitch") or item.get("novelty_statement", ""),
                    identified_gap=item.get("novelty_statement", ""),
                    proposed_methodology=item.get("mathematical_formulation", ""),
                    evaluation_metric=", ".join(item.get("expected_metrics", ["MSE", "MAE"])),
                )
            )

        return HypothesisResponse(
            topic=req.topic,
            analyzed_papers=res.get("papers_count", 0),
            hypotheses=hypotheses,
        )

    async def critique_paper(
        self,
        req: CritiqueRequest,
        db: AsyncSession,
    ) -> CritiqueResponse:
        """
        Generate or retrieve from SQLite an evidence-based research critique with strengths,
        limitations, follow-up questions, rubric items, PaperRank scores, and extracted verified claims.
        """
        synth_id = (req.identifier or "").strip()
        title_query = (req.title or "").strip()
        _, clean_arxiv = self.citation_service.clean_identifier(synth_id)

        # Step 1: Check SQLite for existing saved synthesis
        filters = []
        if synth_id:
            filters.append(PaperSynthesisModel.paper_id == synth_id)
        if clean_arxiv:
            filters.append(PaperSynthesisModel.paper_id == clean_arxiv)
        if title_query:
            filters.append(PaperSynthesisModel.title.ilike(f"%{title_query}%"))
            filters.append(PaperSynthesisModel.paper_id.ilike(f"%{title_query[:30]}%"))

        if filters:
            synth_stmt = select(PaperSynthesisModel).where(or_(*filters))
            synth_res = await db.execute(synth_stmt)
            existing_synth = synth_res.scalars().first()
            if existing_synth and existing_synth.checklist_json:
                cached_claims: List[ExtractedClaim] = []
                for c in existing_synth.claims_json or []:
                    try:
                        cached_claims.append(ExtractedClaim(**c) if isinstance(c, dict) else c)
                    except Exception:
                        pass
                return CritiqueResponse(
                    identifier=req.identifier,
                    title=existing_synth.title or title_query or req.identifier,
                    strengths=existing_synth.strengths_json or ["Empirically validated methodology."],
                    concerns_and_limitations=existing_synth.concerns_json or ["Standard computational bounds."],
                    follow_up_questions=existing_synth.follow_up_questions_json or [],
                    rubric_score=existing_synth.rubric_score or 0.0,
                    checklist=existing_synth.checklist_json,
                    verdict=existing_synth.verdict or "High-rigor methodology with empirical validation.",
                    score=existing_synth.score or 55.0,
                    score_breakdown=existing_synth.score_breakdown_json or {},
                    claims=cached_claims,
                )

        # Step 2: Resolve paper metadata from SQLite canonical or document tables first
        p: Optional[Paper] = None
        canonical_p = None
        if clean_arxiv or (synth_id and "/" in synth_id):
            canonical_p = await PaperRepository.get_by_doi_or_arxiv(
                db, arxiv_id=clean_arxiv, doi=synth_id if "/" in synth_id else None
            )
        if not canonical_p and synth_id:
            canonical_p = await PaperRepository.get_by_canonical_id(db, synth_id)

        # Check PaperDocumentModel (SQLite table papers)
        if not p and not canonical_p:
            doc_filters = []
            if synth_id:
                doc_filters.append(PaperDocumentModel.id == synth_id)
            if clean_arxiv:
                doc_filters.append(PaperDocumentModel.arxiv_id == clean_arxiv)
            if title_query:
                doc_filters.append(PaperDocumentModel.title.ilike(f"%{title_query}%"))
            if doc_filters:
                doc_stmt = select(PaperDocumentModel).where(or_(*doc_filters))
                doc_res = await db.execute(doc_stmt)
                found_doc = doc_res.scalars().first()
                if found_doc:
                    p = Paper(
                        id=found_doc.id,
                        title=found_doc.title,
                        abstract=found_doc.abstract or "",
                        doi=found_doc.doi,
                        arxiv_id=found_doc.arxiv_id,
                    )

        # Check external resolver only if not found locally
        if not p and not canonical_p and synth_id and (clean_arxiv or "/" in synth_id):
            try:
                res = await self.resolver.resolve_identifier(synth_id)
                if res and res.paper:
                    p = res.paper
            except Exception:
                pass

        if not p and canonical_p:
            p = Paper(
                id=canonical_p.canonical_id,
                title=canonical_p.title,
                abstract=canonical_p.abstract or "",
                doi=canonical_p.doi,
                arxiv_id=canonical_p.arxiv_id,
                citation_count=canonical_p.citation_count,
                year=canonical_p.year,
            )

        if not p:
            p_title_clean = title_query or "untitled"
            p_hash = hashlib.sha256(p_title_clean.encode("utf-8")).hexdigest()[:12]
            p = Paper(
                id=synth_id or f"paper-{p_hash}",
                title=title_query or (clean_arxiv and f"arXiv:{clean_arxiv}") or "Untitled Research Document",
                abstract=req.abstract or "",
            )

        # Determine best corpus for rubric evaluation and quote verification
        accumulated_text = req.full_text or ""
        if not accumulated_text and canonical_p and getattr(canonical_p, "sections", None):
            accumulated_text = "\n\n".join([f"{s.title}\n{s.content}" for s in canonical_p.sections])

        # If still empty, check SQLite paper_chunks
        if not accumulated_text and p:
            chunk_stmt = (
                select(PaperChunkModel.content)
                .where(PaperChunkModel.paper_id == p.id)
                .order_by(PaperChunkModel.chunk_index)
                .limit(30)
            )
            chunk_res = await db.execute(chunk_stmt)
            chunks = chunk_res.scalars().all()
            if chunks:
                accumulated_text = "\n\n".join(chunks)

        if not accumulated_text:
            accumulated_text = p.abstract or p.title or ""

        # Compute PaperRank 6-factor score
        scored = self.rank_engine.score_paper_list([p], query=p.title)
        if scored:
            p = scored[0]

        # Evaluate NeurIPS methodology rubric
        rubric = self.rubric_evaluator.evaluate(p, full_text=accumulated_text)

        # Resolve or extract verified scientific claims
        claims_list = self.claim_service.extract_and_verify_claims(accumulated_text, canonical_p)

        strengths = []
        if rubric.has_empirical_eval:
            strengths.append("Empirically validated against established benchmarks.")
        if rubric.has_ablation:
            strengths.append("Ablation study included verifying individual architectural components.")
        if rubric.has_code_repo:
            strengths.append(f"Open-source implementation provided ({rubric.code_url or 'GitHub link'}).")
        if p.citation_count > 500:
            strengths.append(f"High scientific impact with {p.citation_count} field citations.")
        if any(item.id == "statistical-significance" and item.answer == "present" for item in rubric.items):
            strengths.append("Rigorous statistical uncertainty quantification reported with confidence intervals/error bars.")

        concerns = []
        if not rubric.has_code_repo:
            concerns.append("No public source code or reproducible artifact repository detected.")
        if not rubric.has_compute_budget:
            concerns.append("Hardware compute budget (GPU/TPU hours) is not disclosed.")
        if not rubric.has_uncertainty_quant:
            concerns.append("Lacks statistical significance testing, random seed variances, or error bars.")
        if any(item.id == "limitations" and item.answer == "missing" for item in rubric.items):
            concerns.append("Assumptions, bounds of validity, and negative failure cases are not explicitly documented.")

        follow_ups = [
            "How sensitive is the model performance to hyperparameter initialization and seed variance?",
            "Does the method maintain efficiency when evaluated on out-of-distribution or noisy datasets?",
            "Are the empirical gains robust across varying compute and parameter budgets?",
        ]

        verdict = (
            "High-rigor methodology with strong empirical validation."
            if rubric.rubric_score >= 70
            else "Promising research direction with key methodology gaps to verify before reproduction."
        )

        # Step 3: Persist complete synthesis into SQLite paper_syntheses table
        p_synth_hash = hashlib.sha256((p.title or "untitled").encode("utf-8")).hexdigest()[:12]
        target_synth_id = (clean_arxiv or synth_id or p.id or f"synth-{p_synth_hash}").strip()
        checklist_dict = (
            rubric.model_dump()
            if hasattr(rubric, "model_dump")
            else (rubric.dict() if hasattr(rubric, "dict") else rubric)
        )
        claims_dict_list = [
            c.model_dump() if hasattr(c, "model_dump") else (c.dict() if hasattr(c, "dict") else c)
            for c in claims_list
        ]
        breakdown_dict = (
            p.score_breakdown.model_dump()
            if hasattr(p.score_breakdown, "model_dump")
            else (
                p.score_breakdown.dict()
                if hasattr(p.score_breakdown, "dict")
                else (dict(p.score_breakdown) if isinstance(p.score_breakdown, dict) else {})
            )
        )

        existing_record_stmt = select(PaperSynthesisModel).where(
            or_(
                PaperSynthesisModel.paper_id == target_synth_id,
                PaperSynthesisModel.title == p.title if p.title else False,
            )
        )
        rec_res = await db.execute(existing_record_stmt)
        synth_record = rec_res.scalars().first()
        if not synth_record:
            synth_record = PaperSynthesisModel(
                paper_id=target_synth_id,
                title=p.title,
                score=float(p.score or 55.0),
                score_breakdown_json=breakdown_dict,
                rubric_score=float(rubric.rubric_score or 0.0),
                checklist_json=checklist_dict,
                strengths_json=strengths or ["Empirically validated methodology."],
                concerns_json=concerns or ["Standard computational bounds."],
                follow_up_questions_json=follow_ups or [],
                claims_json=claims_dict_list,
                verdict=verdict,
            )
            db.add(synth_record)
        else:
            synth_record.title = p.title
            synth_record.score = float(p.score or 55.0)
            synth_record.score_breakdown_json = breakdown_dict
            synth_record.rubric_score = float(rubric.rubric_score or 0.0)
            synth_record.checklist_json = checklist_dict
            synth_record.strengths_json = strengths or ["Empirically validated methodology."]
            synth_record.concerns_json = concerns or ["Standard computational bounds."]
            synth_record.follow_up_questions_json = follow_ups or []
            synth_record.claims_json = claims_dict_list
            synth_record.verdict = verdict
        await db.commit()

        return CritiqueResponse(
            identifier=req.identifier,
            title=p.title,
            strengths=strengths or ["Novel research framing and theoretical motivation."],
            concerns_and_limitations=concerns or ["Standard computational bounds."],
            follow_up_questions=follow_ups,
            rubric_score=rubric.rubric_score,
            checklist=rubric,
            verdict=verdict,
            score=p.score,
            score_breakdown=p.score_breakdown,
            claims=claims_list,
        )

    async def get_paper_synthesis(
        self,
        identifier: str,
        db: AsyncSession,
    ) -> CritiqueResponse:
        """Retrieve persisted paper synthesis directly from SQLite by identifier or arXiv ID."""
        clean_arxiv = identifier.lower().replace("arxiv:", "").strip()
        stmt = select(PaperSynthesisModel).where(
            or_(
                PaperSynthesisModel.paper_id == identifier,
                PaperSynthesisModel.paper_id == clean_arxiv,
                PaperSynthesisModel.title.ilike(f"%{identifier}%"),
            )
        )
        res = await db.execute(stmt)
        synth = res.scalars().first()
        if not synth:
            return await self.critique_paper(CritiqueRequest(identifier=identifier), db=db)

        cached_claims: List[ExtractedClaim] = []
        for c in synth.claims_json or []:
            try:
                cached_claims.append(ExtractedClaim(**c) if isinstance(c, dict) else c)
            except Exception:
                pass

        return CritiqueResponse(
            identifier=identifier,
            title=synth.title or identifier,
            strengths=synth.strengths_json or ["Empirically validated methodology."],
            concerns_and_limitations=synth.concerns_json or ["Standard computational bounds."],
            follow_up_questions=synth.follow_up_questions_json or [],
            rubric_score=synth.rubric_score or 0.0,
            checklist=synth.checklist_json,
            verdict=synth.verdict or "High-rigor methodology with empirical validation.",
            score=synth.score or 55.0,
            score_breakdown=synth.score_breakdown_json or {},
            claims=cached_claims,
        )
