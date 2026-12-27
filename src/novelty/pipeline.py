"""
Module: src/novelty/pipeline.py

What this file does:
Orchestrates the 8-stage Scientific Novelty & Gap Analysis pipeline and exposes
the backward-compatible `GraphNoveltyEngine` facade used by existing API routes,
MCP tools, and test suites.

Classes & Functions:
- NoveltyPipeline: Executes Stages 1-8 sequentially with versioned caching,
  provider failure handling, and structured telemetry.
- GraphNoveltyEngine: Backward-compatible wrapper delegating to NoveltyPipeline
  and NoveltyPersistence.
"""
import asyncio
from typing import Any, Dict, List, Optional

from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.core.logger import logger
from src.graph.gap_engine import GapDetectionEngine
from src.graph.store import ResearchGraphStore, get_research_graph_store
from src.novelty.candidate_generator import CandidateGenerator
from src.novelty.evaluator import ProposalEvaluator
from src.novelty.gap_extractor import ResearchGapExtractor
from src.novelty.grounding import ResearchGrounder
from src.novelty.paper_analyzer import PaperAnalyzer
from src.novelty.persistence import NoveltyPersistence
from src.novelty.prior_art import PriorArtVerifier
from src.novelty.proposal_synthesizer import ProposalSynthesizer
from src.novelty.provider_orchestrator import ProviderOrchestrator
from src.novelty.schemas import NoveltyItem, PriorArtAssessment, PriorArtStatus
from src.providers.base import BaseLLMProvider


class NoveltyPipeline:
    """8-stage evidence-grounded scientific novelty synthesis pipeline."""

    def __init__(
        self,
        store: Optional[ResearchGraphStore] = None,
        provider: Optional[BaseLLMProvider] = None,
        db_path: str = "./data/research_copilot.db",
    ):
        self.store = store or get_research_graph_store(db_path=db_path)
        self.db_path = db_path
        self.orchestrator = ProviderOrchestrator(default_provider=provider)
        self.gap_engine = GapDetectionEngine(store=self.store)
        self.grounder = ResearchGrounder(store=self.store, db_path=db_path)
        self.analyzer = PaperAnalyzer(self.orchestrator)
        self.gap_extractor = ResearchGapExtractor(self.orchestrator, self.gap_engine)
        self.candidate_generator = CandidateGenerator(self.orchestrator)
        self.prior_art_verifier = PriorArtVerifier()
        self.synthesizer = ProposalSynthesizer(self.orchestrator)
        self.evaluator = ProposalEvaluator()
        self.persistence = NoveltyPersistence(store=self.store, db_path=db_path)

    async def run(
        self,
        workspace_id: Optional[str] = None,
        topic: Optional[str] = None,
        paper_ids: Optional[List[str]] = None,
        provider_name: str = "gemini",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        force_refresh: bool = False,
        analysis_mode: str = "focused",
        verify_prior_art: bool = True,
    ) -> Dict[str, Any]:
        """Execute the 8-stage pipeline for a single provider."""
        # Stage 1: Research Grounding
        context = await self.grounder.ground(
            workspace_id=workspace_id,
            topic=topic,
            paper_ids=paper_ids,
        )
        ws_key = workspace_id or "global"
        target_pids = [p.id for p in context.papers]

        active_provider, eng_name, model_str = await self.orchestrator.resolve(
            provider_name=provider_name,
            api_key=api_key,
            model=model,
            base_url=base_url,
        )

        # Versioned Cache Lookup
        cache_key = self.persistence.compute_cache_key(
            paper_ids=target_pids,
            provider=eng_name,
            model=model_str,
            content_hash=context.content_hash,
            graph_version=context.graph_version,
            analysis_mode=analysis_mode,
            verify_prior_art=verify_prior_art,
        )
        if not force_refresh and target_pids:
            cached = await self.persistence.get_cached(ws_key, cache_key)
            if cached:
                items = [NoveltyItem(**it).model_dump() for it in cached]
                return {
                    "status": "cached",
                    "workspace_id": ws_key,
                    "topic": context.topic,
                    "provider": eng_name,
                    "model": model_str,
                    "cached": True,
                    "llm_called": False,
                    "papers_count": len(target_pids),
                    "gaps_count": len(items),
                    "novelties": items,
                }

        # Stage 2: Structured Paper Analysis
        stage_errors: List[Dict[str, str]] = []
        analyses = await self.analyzer.analyze_papers(
            context.papers, active_provider, model_str,
            provider_name=eng_name, stage_errors=stage_errors,
        )

        # Stage 3: Research Gap Extraction
        gaps = await self.gap_extractor.extract_gaps(
            context, analyses, active_provider, model_str,
            provider_name=eng_name, stage_errors=stage_errors,
        )

        # Stage 4: Novelty Candidate Generation & Deduplication
        max_cands = 4 if analysis_mode == "comprehensive" else 3
        candidates = await self.candidate_generator.generate_candidates(
            context, analyses, gaps, active_provider, model_str,
            max_candidates=max_cands, provider_name=eng_name, stage_errors=stage_errors,
        )

        # Stage 5: Prior-Art Verification
        prior_art_map: Dict[str, PriorArtAssessment] = {}
        if verify_prior_art and candidates:
            pa_results = await asyncio.gather(
                *[
                    self.prior_art_verifier.verify_candidate(c, context.papers, run_external_search=True)
                    for c in candidates
                ],
                return_exceptions=True,
            )
            for cand, pa in zip(candidates, pa_results):
                if isinstance(pa, PriorArtAssessment):
                    prior_art_map[cand.id] = pa
                elif isinstance(pa, Exception):
                    logger.warning("[Novelty:prior_art] Verification failed for '%s': %s", cand.id, type(pa).__name__)
                    stage_errors.append({
                        "stage": "prior_art",
                        "code": "prior_art_error",
                        "message": f"Prior-art check failed ({type(pa).__name__}).",
                    })

        # Stage 6: Proposal Synthesis
        proposals = await self.synthesizer.synthesize(
            context=context,
            analyses=analyses,
            gaps=gaps,
            candidates=candidates,
            prior_art_map=prior_art_map,
            provider=active_provider,
            model=model_str,
            engine_name=eng_name,
            stage_errors=stage_errors,
        )

        # When ALL LLM stages failed with provider errors and yielded no proposals, raise classified ChatError
        llm_stage_names = {"paper_analysis", "gap_extraction", "candidate_generation", "proposal_synthesis"}
        failed_llm_stages = {e.get("stage") for e in stage_errors if e.get("stage") in llm_stage_names}
        provider_error_codes = {
            ChatErrorCode.bad_key.value,
            ChatErrorCode.rate_limited.value,
            ChatErrorCode.timeout.value,
            ChatErrorCode.provider_unavailable.value,
        }
        all_llm_provider_failed = (
            not proposals
            and len(failed_llm_stages) >= 3
            and any(e.get("code") in provider_error_codes for e in stage_errors)
        )
        if all_llm_provider_failed:
            first_err = next((e for e in stage_errors if e.get("code") in provider_error_codes), stage_errors[0])
            code = ChatErrorCode(first_err["code"]) if first_err.get("code") in {c.value for c in ChatErrorCode} else ChatErrorCode.provider_unavailable
            http_map = {
                ChatErrorCode.bad_key: 401,
                ChatErrorCode.rate_limited: 429,
                ChatErrorCode.timeout: 504,
                ChatErrorCode.provider_unavailable: 503,
            }
            raise ChatError(
                code=code,
                message=first_err.get("message") or "LLM provider failed during novelty synthesis.",
                retryable=(code != ChatErrorCode.bad_key),
                http_status=http_map.get(code, 502),
            )

        # Stage 7: Quality Assessment
        evaluated = self.evaluator.evaluate(proposals)
        novelties_dicts = [p.model_dump() for p in evaluated]

        # Stage 8: Persistence & Versioned Cache
        if novelties_dicts:
            await self.persistence.save_cached(ws_key, cache_key, target_pids, novelties_dicts)
            for item in novelties_dicts:
                await self.persistence.save_proposal(item, workspace_id=ws_key, topic=context.topic)

        return {
            "status": "synthesized" if novelties_dicts else "no_results",
            "workspace_id": ws_key,
            "topic": context.topic,
            "provider": eng_name,
            "model": model_str,
            "cached": False,
            "llm_called": True,
            "papers_count": len(target_pids),
            "gaps_count": len(gaps),
            "novelties": novelties_dicts,
            "stage_errors": stage_errors,
        }


class GraphNoveltyEngine:
    """Backward-compatible facade wrapping NoveltyPipeline and NoveltyPersistence."""

    def __init__(
        self,
        store: Optional[ResearchGraphStore] = None,
        provider: Optional[BaseLLMProvider] = None,
        db_path: str = "./data/research_copilot.db",
    ):
        self.pipeline = NoveltyPipeline(store=store, provider=provider, db_path=db_path)
        self.store = self.pipeline.store
        self.provider = provider
        self.gap_engine = self.pipeline.gap_engine
        self.db_path = db_path

    @staticmethod
    def compute_paper_hash(paper_ids: List[str], provider: str = "gemini", model: str = "") -> str:
        return NoveltyPersistence.compute_cache_key(paper_ids=paper_ids, provider=provider, model=model)

    async def synthesize_novelties(
        self,
        workspace_id: Optional[str] = None,
        topic: Optional[str] = None,
        paper_ids: Optional[List[str]] = None,
        provider_name: str = "gemini",
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        force_refresh: bool = False,
        providers: Optional[List[str]] = None,
        provider_keys: Optional[Dict[str, Optional[str]]] = None,
        analysis_mode: str = "focused",
        verify_prior_art: bool = True,
    ) -> Dict[str, Any]:
        target_providers = [p.strip().lower() for p in (providers or []) if p and p.strip()]
        if len(target_providers) > 1:
            results = await asyncio.gather(
                *[
                    self.pipeline.run(
                        workspace_id=workspace_id,
                        topic=topic,
                        paper_ids=paper_ids,
                        provider_name=p,
                        api_key=(provider_keys or {}).get(p),
                        force_refresh=force_refresh,
                        analysis_mode=analysis_mode,
                        verify_prior_art=verify_prior_art,
                    )
                    for p in target_providers
                ],
                return_exceptions=True,
            )
            merged: List[Dict[str, Any]] = []
            ok_providers: List[str] = []
            for p, res in zip(target_providers, results):
                if isinstance(res, dict) and res.get("novelties"):
                    merged.extend(res["novelties"])
                    ok_providers.append(p)
                elif isinstance(res, Exception):
                    logger.warning("[GraphNoveltyEngine] Provider '%s' failed: %s", p, res)

            # No heuristic template fallback when all providers fail; surface honest empty result + errors
            if not merged:
                return {
                    "status": "no_results",
                    "workspace_id": workspace_id or "global",
                    "topic": topic or "Scientific Literature Synthesis",
                    "cached": False,
                    "llm_called": True,
                    "provider": "multi",
                    "providers_run": ok_providers,
                    "papers_count": len(paper_ids or []),
                    "gaps_count": 0,
                    "novelties": [],
                    "stage_errors": [
                        {"stage": "pipeline", "code": "no_results", "message": "No providers produced proposals."}
                    ],
                }

            return {
                "status": "multi_synthesized",
                "workspace_id": workspace_id or "global",
                "topic": topic or "Scientific Literature Synthesis",
                "cached": False,
                "llm_called": True,
                "provider": "multi",
                "providers_run": ok_providers,
                "papers_count": len(paper_ids or []),
                "gaps_count": len(merged),
                "novelties": merged,
            }

        chosen = target_providers[0] if len(target_providers) == 1 else provider_name
        return await self.pipeline.run(
            workspace_id=workspace_id,
            topic=topic,
            paper_ids=paper_ids,
            provider_name=chosen,
            model=model,
            api_key=api_key,
            base_url=base_url,
            force_refresh=force_refresh,
            analysis_mode=analysis_mode,
            verify_prior_art=verify_prior_art,
        )

    async def get_cached_novelties(
        self, workspace_id: str, paper_ids: List[str], provider: str = "gemini", model: str = ""
    ) -> Optional[List[Dict[str, Any]]]:
        key = NoveltyPersistence.compute_cache_key(paper_ids=paper_ids, provider=provider, model=model)
        return await self.pipeline.persistence.get_cached(workspace_id, key)

    async def save_proposal(
        self,
        proposal: Dict[str, Any],
        workspace_id: Optional[str] = None,
        topic: Optional[str] = None,
        is_custom: bool = False,
    ) -> Dict[str, Any]:
        return await self.pipeline.persistence.save_proposal(
            proposal=proposal, workspace_id=workspace_id, topic=topic, is_custom=is_custom
        )

    async def get_saved_proposals(
        self, workspace_id: Optional[str] = None, topic: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        return await self.pipeline.persistence.get_saved_proposals(
            workspace_id=workspace_id, topic=topic, limit=limit
        )

    async def delete_saved_proposal(self, proposal_id: str) -> bool:
        return await self.pipeline.persistence.delete_proposal(proposal_id)

    async def clear_all_proposals(self, workspace_id: Optional[str] = None) -> int:
        return await self.pipeline.persistence.clear_proposals(workspace_id=workspace_id)

    async def add_novelty_candidate_node(
        self, workspace_id: str, novelty: Dict[str, Any]
    ) -> Dict[str, Any]:
        return await self.pipeline.persistence.add_candidate_to_graph(workspace_id, novelty)
