"""
Module: src/intelligence/semantic_graph.py

What this file does:
Provides domain services and Pydantic models for semantic graph traversal, cross-paper
side-by-side comparison matrices, entity clustering, and grounded research gap extraction.

Classes:
- CompareResearchGap, CompareMatrixItem, CrossPaperGap: Matrix row and gap data models.
- CompareRequest, CompareResponse: Multi-paper comparison contract schemas.
- ExtractGapsRequest, ExtractGapsResponse: Paper research gap extraction contract schemas.
- SemanticGraphService: Service orchestrating graph traversal, paper comparison matrices,
  shared entity aggregation, dual-layer caching, and gap persistence.
"""
import hashlib
import json
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logger import logger
from src.core.models import PaperSynthesisModel
from src.core.normalized_models import NormalizedPaperModel, ResearchGapModel
from src.core.paper_repository import PaperRepository
from src.core.schemas import Author, Paper
from src.engines.access_resolver import AccessResolver
from src.engines.gap_extractor import ScientificGapExtractor
from src.engines.paper_rank import PaperRankEngine
from src.engines.rubric_evaluator import RubricEvaluator
from src.intelligence.citations import CitationProvenanceService
from src.rag.active_cache import ActivePaperCache


class CompareResearchGap(BaseModel):
    id: str
    category: str
    title: str
    description: str
    evidence_text: Optional[str] = None
    proposed_direction: Optional[str] = None
    source_origin: str = "database_verified"  # "database_verified" | "graph_engine" | "extracted_fallback" | "ai_inferred"


class CompareMatrixItem(BaseModel):
    id: str
    title: str
    year: Optional[int] = None
    citations: int = 0
    score: Optional[float] = None
    has_ablation: bool = False
    has_baselines: bool = False
    has_code_repo: bool = False
    code_url: Optional[str] = None
    has_compute_budget: bool = False
    compute_details: Optional[str] = None
    has_limitations: bool = False
    authors: List[str] = Field(default_factory=list)
    abstract: Optional[str] = None
    primary_source: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    venue: Optional[str] = None
    research_gaps: List[CompareResearchGap] = Field(default_factory=list)
    gaps_count: int = 0
    gaps_source: str = "none"  # "database_verified" | "graph_engine" | "extracted_fallback" | "ai_inferred"
    limitations: List[str] = Field(default_factory=list)
    open_questions: List[str] = Field(default_factory=list)
    methodology: Optional[str] = None
    contributions: List[str] = Field(default_factory=list)
    benchmarks: List[Dict[str, Any]] = Field(default_factory=list)
    code_repositories: List[Dict[str, Any]] = Field(default_factory=list)
    rubric_score: Optional[float] = None
    verdict: Optional[str] = None
    has_db_record: bool = False
    features_checklist: Dict[str, str] = Field(default_factory=dict)


class CrossPaperGap(BaseModel):
    title: str
    description: str
    method: Optional[str] = None
    dataset_or_task: Optional[str] = None
    paper_ids: List[str] = Field(default_factory=list)
    gap_type: str = "combinatorial_unexplored"


class CompareRequest(BaseModel):
    identifiers: List[str]
    force_refresh: bool = False


class CompareResponse(BaseModel):
    papers_count: int
    matrix: List[CompareMatrixItem]
    cross_paper_gaps: List[CrossPaperGap] = Field(default_factory=list)
    shared_methods: List[str] = Field(default_factory=list)
    shared_datasets: List[str] = Field(default_factory=list)
    synthesis_summary: Optional[str] = None


class ExtractGapsRequest(BaseModel):
    identifier: str
    title: Optional[str] = None
    abstract: Optional[str] = None
    force_refresh: bool = False


class ExtractGapsResponse(BaseModel):
    paper_id: str
    title: str
    gaps: List[CompareResearchGap]
    source: str
    saved_to_db: bool


class SemanticGraphService:
    """Service handling multi-paper comparison matrices, semantic graph traversal, and gap discovery."""

    COMPARE_MATRIX_TTL = 900.0  # 15 minutes

    def __init__(
        self,
        resolver: Optional[AccessResolver] = None,
        rubric_evaluator: Optional[RubricEvaluator] = None,
        rank_engine: Optional[PaperRankEngine] = None,
        gap_extractor: Optional[ScientificGapExtractor] = None,
        active_cache: Optional[ActivePaperCache] = None,
        citation_service: Optional[CitationProvenanceService] = None,
    ):
        self.resolver = resolver or AccessResolver()
        self.rubric_evaluator = rubric_evaluator or RubricEvaluator()
        self.rank_engine = rank_engine or PaperRankEngine()
        self.gap_extractor = gap_extractor or ScientificGapExtractor()
        self.active_cache = active_cache or ActivePaperCache()
        self.citation_service = citation_service or CitationProvenanceService()
        self.in_memory_cache: Dict[str, Tuple[float, CompareResponse]] = {}

    def invalidate_cache_for_paper(self, identifier: str, clean_arxiv: Optional[str] = None) -> None:
        """Purge cached comparison matrices containing a modified paper identifier."""
        for k in list(self.in_memory_cache.keys()):
            if identifier in k or (clean_arxiv and clean_arxiv in k):
                self.in_memory_cache.pop(k, None)

    async def compare_papers(
        self,
        req: CompareRequest,
        db: AsyncSession,
    ) -> CompareResponse:
        """Compare multiple scientific papers side-by-side on methodology, code, compute, and verified research gaps."""
        if not req.identifiers:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Must provide at least one identifier.",
            )

        sorted_ids = sorted(req.identifiers)
        raw_key = "|".join(sorted_ids)
        key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
        redis_key = f"compare_matrix:{key_hash}"

        # Dual-layer cache check
        if not req.force_refresh:
            if raw_key in self.in_memory_cache:
                cached_ts, cached_resp = self.in_memory_cache[raw_key]
                if time.time() - cached_ts < self.COMPARE_MATRIX_TTL:
                    return cached_resp

            cached_redis = await self.active_cache.get_json(redis_key)
            if cached_redis:
                try:
                    resp_obj = CompareResponse(**cached_redis)
                    self.in_memory_cache[raw_key] = (time.time(), resp_obj)
                    return resp_obj
                except Exception as e:
                    logger.debug("[Compare] Failed parsing Redis comparison cache: %s", e)

        matrix_items: List[CompareMatrixItem] = []

        # Pre-fetch relevant synthesis gaps once for all requested identifiers
        synthesis_gaps_by_paper: Dict[str, List[Dict[str, Any]]] = {}
        try:
            cache_stmt = text("SELECT synthesis_json FROM graph_synthesis_cache ORDER BY updated_at DESC LIMIT 50")
            cache_rows = (await db.execute(cache_stmt)).fetchall()
            for (s_json,) in cache_rows:
                try:
                    s_data = json.loads(s_json) if isinstance(s_json, str) else s_json
                    for g in s_data.get("research_gaps", []):
                        for pid in g.get("paper_ids") or []:
                            synthesis_gaps_by_paper.setdefault(pid, []).append(g)
                except Exception:
                    pass
        except Exception as e:
            logger.debug("[Compare] Graph synthesis cache pre-fetch note: %s", e)

        for identifier in req.identifiers:
            p: Optional[Paper] = None
            canon = None
            raw_id, clean_arxiv = self.citation_service.clean_identifier(identifier)
            has_db_record = False

            # Step 1: Check normalized canonical papers in SQLite first
            try:
                canon = await PaperRepository.get_by_doi_or_arxiv(
                    db,
                    doi=raw_id if "/" in raw_id and not raw_id.startswith("s2:") else None,
                    arxiv_id=clean_arxiv,
                )
                if not canon:
                    canon = await PaperRepository.get_by_canonical_id(db, raw_id)
                if not canon and clean_arxiv:
                    canon_stmt = select(NormalizedPaperModel).where(
                        or_(
                            NormalizedPaperModel.canonical_id == raw_id,
                            NormalizedPaperModel.arxiv_id == clean_arxiv,
                            NormalizedPaperModel.canonical_id == f"arxiv:{clean_arxiv}",
                            NormalizedPaperModel.doi == raw_id,
                            NormalizedPaperModel.title.ilike(f"%{raw_id[:40]}%"),
                        )
                    )
                    canon_rec = (await db.execute(canon_stmt)).scalars().first()
                    if canon_rec:
                        canon = PaperRepository._to_canonical_entity(canon_rec)

                if canon:
                    has_db_record = True
                    p = Paper(
                        id=canon.canonical_id,
                        title=canon.title,
                        abstract=canon.abstract,
                        year=canon.year,
                        citation_count=canon.citation_count,
                        arxiv_id=canon.arxiv_id,
                        doi=canon.doi,
                        is_open_access=canon.is_open_access,
                    )
            except Exception as e:
                logger.debug("[Compare] SQLite canonical lookup note: %s", e)

            # Step 2: Check SQLite synthesis table if canon was not found
            synth_rec = None
            try:
                synth_filters = [
                    PaperSynthesisModel.paper_id == raw_id,
                    PaperSynthesisModel.paper_id == identifier,
                    PaperSynthesisModel.title.ilike(f"%{raw_id[:40]}%"),
                ]
                if clean_arxiv:
                    synth_filters.append(PaperSynthesisModel.paper_id == clean_arxiv)
                    synth_filters.append(PaperSynthesisModel.paper_id == f"arxiv:{clean_arxiv}")

                synth_stmt = select(PaperSynthesisModel).where(or_(*synth_filters))
                synth_rec = (await db.execute(synth_stmt)).scalars().first()
                if synth_rec:
                    has_db_record = True
                    if not p:
                        p = Paper(
                            id=synth_rec.paper_id,
                            title=synth_rec.title or raw_id,
                            abstract="",
                            score=synth_rec.score,
                        )
            except Exception as e:
                logger.debug("[Compare] SQLite synthesis lookup note: %s", e)

            # Step 2b: Check graph_nodes in SQLite (stores workspace, S2, and discovered papers)
            gn_data: Optional[Dict[str, Any]] = None
            if not p or not p.title or p.title == raw_id:
                try:
                    gn_stmt = text("""
                        SELECT id, data_json FROM graph_nodes 
                        WHERE node_type = 'paper' AND (
                            id = :id1 OR id = :id2 OR id = :id3 OR id = :id4
                        ) LIMIT 1
                    """)
                    gn_row = (
                        await db.execute(
                            gn_stmt,
                            {
                                "id1": raw_id,
                                "id2": identifier,
                                "id3": f"s2:{raw_id.replace('s2:', '')}",
                                "id4": raw_id.replace("s2:", ""),
                            },
                        )
                    ).first()
                    if gn_row and gn_row[1]:
                        gn_data = json.loads(gn_row[1]) if isinstance(gn_row[1], str) else gn_row[1]
                        if gn_data and gn_data.get("title"):
                            p = Paper(
                                id=gn_row[0],
                                title=gn_data.get("title"),
                                abstract=gn_data.get("abstract") or "",
                                year=gn_data.get("year"),
                                doi=gn_data.get("doi"),
                                arxiv_id=gn_data.get("arxiv_id"),
                                citation_count=gn_data.get("citation_count") or 0,
                                authors=[
                                    Author(name=a) if isinstance(a, str) else Author(**a)
                                    for a in gn_data.get("authors", [])
                                ],
                                primary_source=(
                                    "Semantic Scholar"
                                    if "s2:" in str(gn_row[0])
                                    else (gn_data.get("primary_source") or "Open Access")
                                ),
                            )
                            has_db_record = True
                except Exception as e:
                    logger.debug("[Compare] graph_nodes lookup note: %s", e)

            # Step 3: Check external resolver if still not found
            if not p or not p.title or p.title == raw_id:
                try:
                    res = await self.resolver.resolve_identifier(raw_id)
                    if res and res.paper:
                        p = res.paper
                except Exception:
                    pass

            if not p:
                fallback_title = self.citation_service.build_fallback_title(raw_id, clean_arxiv)
                p = Paper(
                    id=raw_id,
                    title=fallback_title,
                    abstract="",
                )

            # Rubric & PaperRank
            rubric = self.rubric_evaluator.evaluate(p)
            if not p.score:
                try:
                    scored = self.rank_engine.score_paper_list([p], query=p.title)
                    if scored:
                        p = scored[0]
                except Exception:
                    pass

            # Step 4: Collect research gaps, limitations, and benchmarks from DB
            found_gaps: List[CompareResearchGap] = []
            limitations_list: List[str] = []
            open_questions_list: List[str] = []
            contributions_list: List[str] = []
            benchmarks_list: List[Dict[str, Any]] = []
            repos_list: List[Dict[str, Any]] = []
            methodology_text: Optional[str] = None
            authors_list: List[str] = []
            primary_source = self.citation_service.resolve_primary_source(canon, raw_id, gn_data)

            if canon:
                authors_list = [a.name for a in canon.authors]
                if canon.research_gaps:
                    for idx, g in enumerate(canon.research_gaps):
                        g_hash = hashlib.sha256(g.description.encode("utf-8")).hexdigest()[:12]
                        found_gaps.append(
                            CompareResearchGap(
                                id=f"gap-db-{idx}-{g_hash}",
                                category=g.category,
                                title=f"{g.category.replace('_', ' ').title()}: {g.description[:45]}...",
                                description=g.description,
                                evidence_text=g.evidence_text,
                                proposed_direction=g.proposed_direction,
                                source_origin="database_verified",
                            )
                        )
                if canon.summary:
                    limitations_list.extend(canon.summary.limitations or [])
                    open_questions_list.extend(canon.summary.open_questions or [])
                    contributions_list.extend(canon.summary.contributions or [])
                    methodology_text = canon.summary.methodology
                if canon.benchmarks:
                    for b in canon.benchmarks:
                        benchmarks_list.append({
                            "task": b.task,
                            "dataset": b.dataset,
                            "metric": b.metric,
                            "value": b.value,
                            "model": b.model,
                        })
                if canon.code_repositories:
                    for r in canon.code_repositories:
                        repos_list.append({
                            "url": r.url,
                            "stars": r.stars,
                            "framework": r.framework,
                            "is_official": r.is_official,
                        })

            if synth_rec:
                for c in synth_rec.concerns_json or []:
                    if c not in limitations_list:
                        limitations_list.append(c)
                for q in synth_rec.follow_up_questions_json or []:
                    if q not in open_questions_list:
                        open_questions_list.append(q)

            # Check knowledge graph tables (graph_edges & graph_nodes)
            try:
                edge_stmt = text(
                    "SELECT gn.id, gn.node_type, gn.data_json "
                    "FROM graph_edges ge "
                    "JOIN graph_nodes gn ON ge.target_id = gn.id "
                    "WHERE ge.source_id IN (:id1, :id2, :id3) AND (ge.relation = 'has_gap' OR gn.node_type = 'gap')"
                )
                edge_rows = (
                    await db.execute(
                        edge_stmt,
                        {
                            "id1": identifier,
                            "id2": clean_arxiv,
                            "id3": f"arxiv:{clean_arxiv}",
                        },
                    )
                ).fetchall()
                for row in edge_rows:
                    try:
                        g_data = json.loads(row[2]) if isinstance(row[2], str) else row[2]
                        g_desc = g_data.get("description") or g_data.get("label") or row[0]
                        if not any(g.description == g_desc for g in found_gaps):
                            found_gaps.append(
                                CompareResearchGap(
                                    id=row[0],
                                    category=g_data.get("category") or "combinatorial_gap",
                                    title=g_data.get("title") or f"Knowledge Graph Gap: {row[0]}",
                                    description=g_desc,
                                    evidence_text=g_data.get("evidence") or g_data.get("method"),
                                    proposed_direction=g_data.get("proposed_direction")
                                    or f"Investigate under {g_data.get('dataset_or_task', 'benchmarks')}.",
                                    source_origin="graph_engine",
                                )
                            )
                    except Exception:
                        pass
            except Exception as e:
                logger.debug("[Compare] Graph edges query note: %s", e)

            # Check pre-fetched graph synthesis cache
            matched_synth_gaps: List[Dict[str, Any]] = []
            for target_id in (identifier, clean_arxiv, f"arxiv:{clean_arxiv}"):
                if target_id and target_id in synthesis_gaps_by_paper:
                    matched_synth_gaps.extend(synthesis_gaps_by_paper[target_id])

            for g in matched_synth_gaps:
                g_desc = g.get("description") or g.get("title", "")
                if g_desc and not any(x.description == g_desc for x in found_gaps):
                    g_synth_hash = hashlib.sha256(g_desc.encode("utf-8")).hexdigest()[:12]
                    found_gaps.append(
                        CompareResearchGap(
                            id=f"gap-synth-{g_synth_hash}",
                            category="graph_synthesis",
                            title=g.get("title", "Synthesized Research Gap"),
                            description=g_desc,
                            evidence_text=g.get("method"),
                            proposed_direction=f"Evaluate under {g.get('dataset_or_task', 'novel benchmarks')}.",
                            source_origin="graph_engine",
                        )
                    )

            # Step 5: Fallback extraction if no gaps exist in DB
            if not found_gaps:
                extracted = await self.gap_extractor.extract_gaps(
                    title=p.title,
                    abstract=p.abstract or "",
                    limitations=limitations_list,
                    concerns=(synth_rec.concerns_json if synth_rec else None),
                )
                for item in extracted:
                    found_gaps.append(
                        CompareResearchGap(
                            id=item["id"],
                            category=item["category"],
                            title=item["title"],
                            description=item["description"],
                            evidence_text=item.get("evidence_text"),
                            proposed_direction=item.get("proposed_direction"),
                            source_origin=item.get("source_origin", "extracted_fallback"),
                        )
                    )

                # Persist extracted research gaps to SQLite
                try:
                    target_pid = (
                        canon.canonical_id
                        if canon
                        else (clean_arxiv and f"arxiv:{clean_arxiv}") or identifier
                    ).strip()

                    # Ensure canonical record exists before persisting gaps
                    canon_rec = (await db.execute(
                        select(NormalizedPaperModel).where(NormalizedPaperModel.canonical_id == target_pid)
                    )).scalars().first()
                    if not canon_rec:
                        canon_rec = NormalizedPaperModel(
                            canonical_id=target_pid,
                            title=p.title or target_pid,
                            abstract=p.abstract or "",
                            arxiv_id=clean_arxiv,
                            doi=p.doi,
                            citation_count=p.citation_count or 0,
                            year=p.year,
                        )
                        db.add(canon_rec)
                        await db.flush()

                    # Deduplicate: only add gaps not already saved for this paper
                    existing_gap_descs = set(
                        (await db.execute(
                            select(ResearchGapModel.description).where(ResearchGapModel.paper_id == target_pid)
                        )).scalars().all()
                    )
                    for g in found_gaps:
                        if g.description not in existing_gap_descs:
                            db.add(
                                ResearchGapModel(
                                    paper_id=target_pid,
                                    category=g.category,
                                    description=g.description,
                                    evidence_text=g.evidence_text,
                                    proposed_direction=g.proposed_direction,
                                )
                            )
                            existing_gap_descs.add(g.description)
                    await db.commit()
                    has_db_record = True
                except Exception as e:
                    await db.rollback()
                    logger.debug("[Compare] Could not persist extracted gaps to SQLite: %s", e)

            # Determine overall gap source badge
            gaps_source = "extracted_fallback"
            if any(g.source_origin == "database_verified" for g in found_gaps):
                gaps_source = "database_verified"
            elif any(g.source_origin == "graph_engine" for g in found_gaps):
                gaps_source = "graph_engine"
            elif any(g.source_origin == "ai_inferred" for g in found_gaps):
                gaps_source = "ai_inferred"

            if not authors_list and hasattr(p, "authors") and p.authors:
                authors_list = [a.name if hasattr(a, "name") else str(a) for a in p.authors]

            matrix_items.append(
                CompareMatrixItem(
                    id=p.id,
                    title=p.title,
                    year=p.year,
                    citations=p.citation_count,
                    score=p.score,
                    has_ablation=rubric.has_ablation,
                    has_baselines=rubric.has_baselines,
                    has_code_repo=rubric.has_code_repo or bool(repos_list),
                    code_url=rubric.code_url or (repos_list[0]["url"] if repos_list else None),
                    has_compute_budget=rubric.has_compute_budget,
                    compute_details=rubric.compute_details,
                    has_limitations=bool(limitations_list) or rubric.has_limitations,
                    authors=authors_list,
                    abstract=p.abstract,
                    primary_source=primary_source,
                    doi=p.doi,
                    arxiv_id=p.arxiv_id,
                    research_gaps=found_gaps,
                    gaps_count=len(found_gaps),
                    gaps_source=gaps_source,
                    limitations=limitations_list,
                    open_questions=open_questions_list,
                    methodology=methodology_text,
                    contributions=contributions_list,
                    benchmarks=benchmarks_list,
                    code_repositories=repos_list,
                    rubric_score=synth_rec.rubric_score if synth_rec else rubric.rubric_score,
                    verdict=synth_rec.verdict
                    if synth_rec
                    else (
                        "High-rigor methodology with empirical validation."
                        if rubric.rubric_score >= 70
                        else "Promising empirical method with identified research boundaries."
                    ),
                    has_db_record=has_db_record,
                    features_checklist=rubric.features_checklist or {},
                )
            )

        # Cross-Paper combinatorial synthesis
        raw_cross_gaps = ScientificGapExtractor.synthesize_cross_paper_gaps(
            [item.model_dump() for item in matrix_items]
        )
        cross_paper_gaps = [
            CrossPaperGap(
                title=cg["title"],
                description=cg["description"],
                method=cg.get("method"),
                dataset_or_task=cg.get("dataset_or_task"),
                paper_ids=cg.get("paper_ids", []),
                gap_type=cg.get("gap_type", "combinatorial_unexplored"),
            )
            for cg in raw_cross_gaps
        ]

        # Collect shared methods and datasets across benchmarks
        all_methods: Set[str] = set()
        all_datasets: Set[str] = set()
        for item in matrix_items:
            for b in item.benchmarks:
                if b.get("task"):
                    all_methods.add(b["task"])
                if b.get("dataset"):
                    all_datasets.add(b["dataset"])

        result_resp = CompareResponse(
            papers_count=len(matrix_items),
            matrix=matrix_items,
            cross_paper_gaps=cross_paper_gaps,
            shared_methods=sorted(list(all_methods))[:10],
            shared_datasets=sorted(list(all_datasets))[:10],
            synthesis_summary=(
                f"Compared {len(matrix_items)} scientific papers with "
                f"{sum(m.gaps_count for m in matrix_items)} ground-truthed research gaps "
                f"and {len(cross_paper_gaps)} cross-paper synthesis intersections."
            ),
        )
        self.in_memory_cache[raw_key] = (time.time(), result_resp)
        await self.active_cache.set_json(redis_key, result_resp.model_dump(), ttl=int(self.COMPARE_MATRIX_TTL))
        return result_resp

    async def extract_paper_gaps(
        self,
        req: ExtractGapsRequest,
        db: AsyncSession,
    ) -> ExtractGapsResponse:
        """Extract or force-refresh research gaps for a specific paper and persist them to SQLite."""
        identifier = req.identifier.strip()
        clean_arxiv = identifier.lower().replace("arxiv:", "").strip()
        canon = None

        # Check DB if not force refresh
        if not req.force_refresh:
            canon = await PaperRepository.get_by_doi_or_arxiv(
                db, doi=identifier if "/" in identifier else None, arxiv_id=clean_arxiv
            )
            if not canon:
                canon = await PaperRepository.get_by_canonical_id(db, identifier)
            if canon and canon.research_gaps:
                gaps = [
                    CompareResearchGap(
                        id=f"gap-db-{idx}",
                        category=g.category,
                        title=f"{g.category.replace('_', ' ').title()}: {g.description[:40]}...",
                        description=g.description,
                        evidence_text=g.evidence_text,
                        proposed_direction=g.proposed_direction,
                        source_origin="database_verified",
                    )
                    for idx, g in enumerate(canon.research_gaps)
                ]
                return ExtractGapsResponse(
                    paper_id=canon.canonical_id,
                    title=canon.title,
                    gaps=gaps,
                    source="database_verified",
                    saved_to_db=True,
                )

        title = req.title or identifier
        abstract = req.abstract or ""
        if not abstract:
            try:
                res = await self.resolver.resolve_identifier(identifier)
                if res and res.paper:
                    title = res.paper.title
                    abstract = res.paper.abstract
            except Exception:
                pass

        extracted = await self.gap_extractor.extract_gaps(title=title, abstract=abstract, use_llm=True)
        gaps_result = [
            CompareResearchGap(
                id=item["id"],
                category=item["category"],
                title=item["title"],
                description=item["description"],
                evidence_text=item.get("evidence_text"),
                proposed_direction=item.get("proposed_direction"),
                source_origin=item.get("source_origin", "extracted_fallback"),
            )
            for item in extracted
        ]

        saved = False
        try:
            target_pid = (
                (canon.canonical_id if canon else None)
                or (clean_arxiv and f"arxiv:{clean_arxiv}")
                or identifier
            ).strip()

            # Ensure canonical record exists before persisting gaps
            canon_rec = (await db.execute(
                select(NormalizedPaperModel).where(NormalizedPaperModel.canonical_id == target_pid)
            )).scalars().first()
            if not canon_rec:
                canon_rec = NormalizedPaperModel(
                    canonical_id=target_pid,
                    title=title,
                    abstract=abstract,
                    arxiv_id=clean_arxiv if clean_arxiv != identifier.lower() else None,
                )
                db.add(canon_rec)
                await db.flush()

            # Deduplicate: only add gaps not already saved for this paper
            existing_gap_descs = set(
                (await db.execute(
                    select(ResearchGapModel.description).where(ResearchGapModel.paper_id == target_pid)
                )).scalars().all()
            )
            for g in gaps_result:
                if g.description not in existing_gap_descs:
                    db.add(
                        ResearchGapModel(
                            paper_id=target_pid,
                            category=g.category,
                            description=g.description,
                            evidence_text=g.evidence_text,
                            proposed_direction=g.proposed_direction,
                        )
                    )
                    existing_gap_descs.add(g.description)
            await db.commit()
            saved = True
            # Invalidate cached comparisons involving this paper
            self.invalidate_cache_for_paper(identifier, clean_arxiv)
        except Exception as e:
            await db.rollback()
            logger.debug("[ExtractGaps] SQLite commit note: %s", e)

        return ExtractGapsResponse(
            paper_id=identifier,
            title=title,
            gaps=gaps_result,
            source="ai_inferred" if any(g.source_origin == "ai_inferred" for g in gaps_result) else "extracted_fallback",
            saved_to_db=saved,
        )
