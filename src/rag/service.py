"""
src/rag/service.py
File use: End-to-end single-paper RAG orchestrator supporting Hybrid RAG, GraphRAG, Redis CAG, and optional Searqon web search.
- CitationItem / WebCitationItem / PaperRAGResponse: Pydantic output schemas for paper & web citations and RAG responses.
- PreparedContext: Container holding prepared [system, user] messages, citations, web_sources, mode_used, router_reason, status, and timing stats.
- PaperRAGService.prepare: Runs indexing, QueryRouter, optional GraphRAG, HybridRetriever, optional Searqon search, and ContextBuilder with optional on_status callbacks.
- PaperRAGService.answer_question: Executes prepare() followed by non-streaming provider.complete() and citation extraction.
"""

from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.chat.history import build_retrieval_query
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperDocumentModel
from src.engines.searqon_client import SearqonClient, WebSearchResult
from src.providers.base import BaseLLMProvider, ChatMessage
from src.providers.factory import get_llm_provider, get_llm_provider_async
from src.rag.context_builder import ContextBuilder
from src.rag.graph_retriever import PaperGraphRetriever
from src.rag.ingestion import PaperIngestionService
from src.rag.query_router import QueryRouter
from src.rag.retriever import HybridRetriever

_DEFAULT_GET_LLM_PROVIDER = get_llm_provider


class CitationItem(BaseModel):
    chunk_id: str
    page: int
    section: str
    score: float = 0.0
    excerpt: Optional[str] = None


class WebCitationItem(BaseModel):
    title: str
    url: str
    domain: str = ""
    source: str = "searqon"
    snippet: Optional[str] = None
    published_at: Optional[str] = None
    query: Optional[str] = None


class PaperRAGResponse(BaseModel):
    paper_id: str
    paper_title: Optional[str] = None
    question: str
    answer: str
    citations: List[CitationItem]
    paper_citations: List[CitationItem] = []
    web_sources: List[WebCitationItem] = []
    external_search_used: bool = False
    mode: str = "auto"
    retrieved_chunks_count: int
    cache_hit: bool = False
    retrieval_source: str = "sqlite"
    retrieval_strategy: str = "hybrid"
    sqlite_latency_ms: float = 0.0
    redis_latency_ms: float = 0.0
    retrieval_latency_ms: float = 0.0
    graph_latency_ms: float = 0.0
    web_search_latency_ms: float = 0.0
    context_latency_ms: float = 0.0
    llm_latency_ms: float = 0.0
    total_latency_ms: float = 0.0
    graph_entities_found: int = 0
    graph_relationships_found: int = 0
    status: str = "success"
    provider: Optional[str] = None
    model: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None


@dataclass
class PreparedContext:
    paper_id: str
    paper_title: Optional[str]
    question: str
    messages: List[ChatMessage]
    citations: List[CitationItem] = field(default_factory=list)
    web_sources: List[WebCitationItem] = field(default_factory=list)
    mode_used: str = "paper"
    router_reason: str = ""
    status: str = "success"
    external_search_used: bool = False
    merged_chunks: List[Dict[str, Any]] = field(default_factory=list)
    web_results: List[Any] = field(default_factory=list)
    generated_query: Optional[str] = None
    cache_hit: bool = False
    retrieval_source: str = "sqlite"
    retrieval_strategy: str = "hybrid"
    sqlite_latency_ms: float = 0.0
    redis_latency_ms: float = 0.0
    retrieval_latency_ms: float = 0.0
    graph_latency_ms: float = 0.0
    web_search_latency_ms: float = 0.0
    context_latency_ms: float = 0.0
    overall_start: float = 0.0
    graph_entities_found: int = 0
    graph_relationships_found: int = 0


async def _safe_emit_status(
    on_status: Optional[Callable[[str, str], Awaitable[None]]],
    stage: str,
    message: str,
) -> None:
    if on_status is None:
        return
    try:
        res = on_status(stage, message)
        if hasattr(res, "__await__"):
            await res
    except Exception:
        pass


class PaperRAGService:
    """End-to-end RAG orchestrator supporting Hybrid RAG, GraphRAG, and Redis CAG."""

    def __init__(
        self,
        retriever: Optional[HybridRetriever] = None,
        context_builder: Optional[ContextBuilder] = None,
        ingestion_service: Optional[PaperIngestionService] = None,
        graph_retriever: Optional[PaperGraphRetriever] = None,
        query_router: Optional[QueryRouter] = None,
        active_cache: Optional[Any] = None,
        searqon_client: Optional[SearqonClient] = None,
    ):
        if active_cache is not None:
            self.active_cache = active_cache
        else:
            from src.rag.active_cache import get_active_paper_cache
            self.active_cache = get_active_paper_cache()

        self.retriever = retriever or HybridRetriever(active_cache=self.active_cache)
        self.context_builder = context_builder or ContextBuilder()
        self.ingestion = ingestion_service or PaperIngestionService()
        self.graph_retriever = graph_retriever or PaperGraphRetriever(active_cache=self.active_cache)
        self.query_router = query_router or QueryRouter()
        self.searqon_client = searqon_client or SearqonClient(active_cache=self.active_cache)

    async def prepare(
        self,
        question: str,
        paper_id: str,
        db: AsyncSession,
        top_k: Optional[int] = None,
        mode: str = "auto",
        on_status: Optional[Callable[[str, str], Awaitable[None]]] = None,
        history: Optional[List[ChatMessage]] = None,
        provider_name: Optional[str] = None,
    ) -> PreparedContext:
        """Prepare grounded RAG context, citations, and routing metadata without invoking the LLM."""
        overall_start = time.perf_counter()

        # 1. Fetch paper metadata (from active Redis cache or SQLite)
        paper_title = None
        if self.active_cache:
            try:
                cached_paper = await self.active_cache.get_paper(paper_id)
                if cached_paper:
                    paper_title = cached_paper.get("title")
            except Exception:
                pass

        if not paper_title:
            try:
                doc_stmt = select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id)
                res = await db.execute(doc_stmt)
                if hasattr(res, "scalar_one_or_none"):
                    paper_doc = res.scalar_one_or_none()
                    if hasattr(paper_doc, "__await__"):
                        paper_doc = await paper_doc
                    if paper_doc and hasattr(paper_doc, "title") and isinstance(paper_doc.title, str):
                        paper_title = paper_doc.title
            except Exception:
                pass

        # 2. Ensure paper is indexed in RAG tables
        is_indexed = await self.ingestion.ensure_paper_indexed(paper_id, db)
        if not is_indexed and not paper_title:
            return PreparedContext(
                paper_id=paper_id,
                paper_title=paper_title,
                question=question,
                messages=[],
                mode_used="paper",
                router_reason="paper not found",
                status="paper_not_found",
                overall_start=overall_start,
            )

        # Warm up active cache if not cached yet
        if self.active_cache:
            try:
                if not await self.active_cache.is_cached(paper_id):
                    await self.active_cache.load_paper(paper_id, db)
            except Exception:
                pass

        # 3. Query Routing (Hybrid vs GraphRAG vs Both)
        retrieval_query = build_retrieval_query(question, history or [])
        await _safe_emit_status(on_status, "routing", "Routing query...")
        strategy = self.query_router.route_query(retrieval_query)
        graph_evidence: Optional[Dict[str, Any]] = None
        graph_latency = 0.0
        graph_chunks: List[Dict[str, Any]] = []

        if strategy in ("graph", "both"):
            await _safe_emit_status(on_status, "reading_graph", "Reading paper knowledge graph...")
            t_graph = time.perf_counter()
            try:
                graph_evidence = await self.graph_retriever.graph_search(paper_id=paper_id, query=retrieval_query, db=db)
                graph_chunks = graph_evidence.get("evidence", [])
            except Exception as e:
                logger.warning("[PaperRAGService] Graph search note: %s", e)
            graph_latency = round((time.perf_counter() - t_graph) * 1000, 2)

        # 4. Hybrid Retrieval (if strategy requires text retrieval or graph returned no chunks)
        retrieved_chunks = []
        retrieval_latency = 0.0
        retrieval_source = "sqlite"
        cache_hit = False
        sqlite_lat = 0.0
        redis_lat = 0.0

        if strategy in ("hybrid", "both") or not graph_chunks:
            await _safe_emit_status(on_status, "retrieving_paper", "Searching paper chunks...")
            t_retrieval_start = time.perf_counter()
            retrieved_chunks = await self.retriever.retrieve(
                paper_id=paper_id,
                query=retrieval_query,
                db=db,
                top_k=top_k,
            )
            retrieval_latency = round((time.perf_counter() - t_retrieval_start) * 1000, 2)
            if retrieved_chunks:
                retrieval_source = retrieved_chunks[0].get("retrieval_source", "sqlite")
                fetch_lat = retrieved_chunks[0].get("fetch_latency_ms", 0.0)
                if retrieval_source == "redis":
                    cache_hit = True
                    redis_lat = fetch_lat
                else:
                    sqlite_lat = fetch_lat

        # 5. Merge Evidence
        merged_chunks: List[Dict[str, Any]] = []
        seen_chunk_ids = set()

        for gc in graph_chunks:
            c_id = gc.get("chunk_id")
            if c_id not in seen_chunk_ids:
                seen_chunk_ids.add(c_id)
                merged_chunks.append(gc)

        for rc in retrieved_chunks:
            c_id = rc.get("chunk_id")
            if c_id not in seen_chunk_ids:
                seen_chunk_ids.add(c_id)
                merged_chunks.append(rc)

        # 6. Searqon External Web Research (Triggered based on query intent & mode)
        if hasattr(self.query_router, "decide_external_search"):
            should_search_web, router_reason = self.query_router.decide_external_search(
                query=retrieval_query,
                mode=mode,
                paper_chunks_found=len(merged_chunks),
            )
        else:
            should_search_web = self.query_router.should_search_external(
                query=retrieval_query,
                mode=mode,
                paper_chunks_found=len(merged_chunks),
            )
            router_reason = f"mode: {mode or 'auto'}"

        mode_used = "research" if should_search_web else "paper"
        web_results: List[WebSearchResult] = []
        web_search_latency = 0.0
        generated_query = None

        if should_search_web:
            await _safe_emit_status(on_status, "searching_web", "Searching recent external literature...")
            paper_context = {"title": paper_title}
            if self.active_cache:
                try:
                    c_data = await self.active_cache.get_paper(paper_id)
                    if c_data:
                        paper_context = c_data
                except Exception:
                    pass

            generated_query = self.query_router.generate_search_query(retrieval_query, paper_context=paper_context)
            t_web = time.perf_counter()
            try:
                web_results = await self.searqon_client.search(
                    query=generated_query,
                    paper_id=paper_id,
                    limit=getattr(settings, "web_search_top_k", 5),
                )
            except Exception as e:
                logger.warning("[PaperRAGService] Searqon search failed or timed out: %s", e)
            web_search_latency = round((time.perf_counter() - t_web) * 1000, 2)

        graph_entities_found = len(graph_evidence.get("entities", [])) if graph_evidence else 0
        graph_relationships_found = len(graph_evidence.get("relationships", [])) if graph_evidence else 0

        if not merged_chunks and not (graph_evidence and graph_evidence.get("relationships")) and not web_results:
            logger.info("[PaperRAGService] No relevant chunks, graph relationships, or web results found for '%s'", paper_id)
            return PreparedContext(
                paper_id=paper_id,
                paper_title=paper_title,
                question=question,
                messages=[],
                citations=[],
                web_sources=[],
                mode_used=mode_used,
                router_reason=router_reason,
                status="no_relevant_information",
                external_search_used=False,
                cache_hit=cache_hit,
                retrieval_source=retrieval_source,
                retrieval_strategy=strategy,
                sqlite_latency_ms=sqlite_lat,
                redis_latency_ms=redis_lat,
                retrieval_latency_ms=retrieval_latency,
                graph_latency_ms=graph_latency,
                web_search_latency_ms=web_search_latency,
                overall_start=overall_start,
                graph_entities_found=graph_entities_found,
                graph_relationships_found=graph_relationships_found,
            )

        # 7. Context Construction
        t_ctx_start = time.perf_counter()
        messages = self.context_builder.build_context(
            question=question,
            retrieved_chunks=merged_chunks,
            paper_title=paper_title,
            graph_evidence=graph_evidence,
            web_sources=web_results,
            history=history,
        )
        context_latency = round((time.perf_counter() - t_ctx_start) * 1000, 2)

        raw_citations = self.context_builder.extract_structured_citations("", merged_chunks)
        citations = [CitationItem(**c) for c in raw_citations]
        raw_web_cits = self.context_builder.extract_structured_web_citations("", web_results)
        web_sources = [
            WebCitationItem(
                title=w.get("title", ""),
                url=w.get("url", ""),
                domain=w.get("domain", ""),
                source=w.get("source", "searqon"),
                snippet=w.get("snippet"),
                published_at=w.get("published_at"),
                query=generated_query,
            )
            for w in raw_web_cits
        ]

        return PreparedContext(
            paper_id=paper_id,
            paper_title=paper_title,
            question=question,
            messages=messages,
            citations=citations,
            web_sources=web_sources,
            mode_used=mode_used,
            router_reason=router_reason,
            status="success",
            external_search_used=bool(web_results),
            merged_chunks=merged_chunks,
            web_results=web_results,
            generated_query=generated_query,
            cache_hit=cache_hit,
            retrieval_source=retrieval_source,
            retrieval_strategy=strategy,
            sqlite_latency_ms=sqlite_lat,
            redis_latency_ms=redis_lat,
            retrieval_latency_ms=retrieval_latency,
            graph_latency_ms=graph_latency,
            web_search_latency_ms=web_search_latency,
            context_latency_ms=context_latency,
            overall_start=overall_start,
            graph_entities_found=graph_entities_found,
            graph_relationships_found=graph_relationships_found,
        )

    async def answer_question(
        self,
        paper_id: str,
        question: str,
        db: AsyncSession,
        top_k: Optional[int] = None,
        llm_model: Optional[str] = None,
        mode: str = "auto",
        provider_name: Optional[str] = None,
        history: Optional[List[ChatMessage]] = None,
    ) -> PaperRAGResponse:
        """Executes hybrid retrieval, builds grounded context, queries LLM, and formats structured citations."""
        prepared = await self.prepare(
            question=question,
            paper_id=paper_id,
            db=db,
            top_k=top_k,
            mode=mode,
            history=history,
            provider_name=provider_name,
        )

        if prepared.status == "paper_not_found":
            return PaperRAGResponse(
                paper_id=paper_id,
                paper_title=prepared.paper_title,
                question=question,
                answer=f"Paper '{paper_id}' not found or has not been ingested yet. Please upload or ingest the paper first.",
                citations=[],
                paper_citations=[],
                web_sources=[],
                external_search_used=False,
                mode=mode,
                retrieved_chunks_count=0,
                retrieval_latency_ms=0.0,
                llm_latency_ms=0.0,
                total_latency_ms=round((time.perf_counter() - prepared.overall_start) * 1000, 2),
                status="paper_not_found",
            )

        if prepared.status == "no_relevant_information":
            total_ms = int((time.perf_counter() - prepared.overall_start) * 1000)
            return PaperRAGResponse(
                paper_id=paper_id,
                paper_title=prepared.paper_title,
                question=question,
                answer="I couldn't find enough information about this in the paper or external search.",
                citations=[],
                paper_citations=[],
                web_sources=[],
                external_search_used=False,
                mode=mode,
                retrieved_chunks_count=0,
                cache_hit=prepared.cache_hit,
                retrieval_source=prepared.retrieval_source,
                retrieval_strategy=prepared.retrieval_strategy,
                sqlite_latency_ms=prepared.sqlite_latency_ms,
                redis_latency_ms=prepared.redis_latency_ms,
                retrieval_latency_ms=prepared.retrieval_latency_ms,
                graph_latency_ms=prepared.graph_latency_ms,
                web_search_latency_ms=prepared.web_search_latency_ms,
                llm_latency_ms=0.0,
                total_latency_ms=round(float(total_ms), 2),
                graph_entities_found=prepared.graph_entities_found,
                graph_relationships_found=prepared.graph_relationships_found,
                status="no_relevant_information",
                provider=provider_name or None,
                model=llm_model or None,
                usage={
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "latency_ms": total_ms,
                    "first_token_ms": None,
                    "estimated": False,
                },
            )

        # 8. LLM Synthesis
        t_llm_start = time.perf_counter()
        if get_llm_provider is not _DEFAULT_GET_LLM_PROVIDER:
            provider = get_llm_provider(provider_name=provider_name or "", model=llm_model or "")
        else:
            provider = await get_llm_provider_async(provider_name=provider_name or "", model=llm_model or "")
        reported_usage = None
        try:
            if isinstance(provider, BaseLLMProvider):
                raw_reply, reported_usage = await provider.complete_ex(prepared.messages, model=llm_model)
            else:
                raw_reply = await provider.complete(prepared.messages, model=llm_model)
            llm_latency = round((time.perf_counter() - t_llm_start) * 1000, 2)
        except Exception as e:
            logger.warning("[PaperRAGService] LLM provider failed (%s), falling back to extractive synthesis", e)
            llm_latency = round((time.perf_counter() - t_llm_start) * 1000, 2)
            raw_reply = "Based on the retrieved document segments: " + " ".join(
                f"{c.get('content', '')} [p.{c.get('page_number', 1)}]"
                for c in prepared.merged_chunks[:2]
            )

        # 9. Extract and Verify Citations
        raw_citations = self.context_builder.extract_structured_citations(raw_reply, prepared.merged_chunks)
        citations = [CitationItem(**c) for c in raw_citations]

        raw_web_cits = self.context_builder.extract_structured_web_citations(raw_reply, prepared.web_results)
        web_sources = [
            WebCitationItem(
                title=w.get("title", ""),
                url=w.get("url", ""),
                domain=w.get("domain", ""),
                source=w.get("source", "searqon"),
                snippet=w.get("snippet"),
                published_at=w.get("published_at"),
                query=prepared.generated_query,
            )
            for w in raw_web_cits
        ]

        total_latency = round((time.perf_counter() - prepared.overall_start) * 1000, 2)
        if reported_usage is not None and (
            reported_usage.prompt_tokens is not None or reported_usage.completion_tokens is not None
        ):
            pt = reported_usage.prompt_tokens
            ct = reported_usage.completion_tokens
            est = False
        else:
            pt = sum(len(m.content or "") for m in prepared.messages) // 4
            ct = len(raw_reply or "") // 4
            est = True
        usage_dict = {
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": (pt + ct) if (pt is not None and ct is not None) else None,
            "latency_ms": int(total_latency),
            "first_token_ms": None,
            "estimated": est,
        }
        cand_model = llm_model or getattr(provider, "model", None) or getattr(provider, "default_model", None)
        resolved_model = cand_model if isinstance(cand_model, str) else None
        cand_prov = provider_name or getattr(provider, "provider_name", None)
        resolved_prov = cand_prov if isinstance(cand_prov, str) else None
        logger.info(
            "[PaperRAGService] Completed query for paper '%s': mode=%s, strategy=%s, source=%s, chunks=%d, paper_cits=%d, web_cits=%d (retrieval=%sms, graph=%sms, web=%sms, llm=%sms, total=%sms)",
            paper_id,
            mode,
            prepared.retrieval_strategy,
            prepared.retrieval_source,
            len(prepared.merged_chunks),
            len(citations),
            len(web_sources),
            prepared.retrieval_latency_ms,
            prepared.graph_latency_ms,
            prepared.web_search_latency_ms,
            llm_latency,
            total_latency,
        )

        return PaperRAGResponse(
            paper_id=paper_id,
            paper_title=prepared.paper_title,
            question=question,
            answer=raw_reply,
            citations=citations,
            paper_citations=citations,
            web_sources=web_sources,
            external_search_used=prepared.external_search_used,
            mode=mode,
            retrieved_chunks_count=len(prepared.merged_chunks),
            cache_hit=prepared.cache_hit,
            retrieval_source=prepared.retrieval_source,
            retrieval_strategy=prepared.retrieval_strategy,
            sqlite_latency_ms=prepared.sqlite_latency_ms,
            redis_latency_ms=prepared.redis_latency_ms,
            retrieval_latency_ms=prepared.retrieval_latency_ms,
            graph_latency_ms=prepared.graph_latency_ms,
            web_search_latency_ms=prepared.web_search_latency_ms,
            context_latency_ms=prepared.context_latency_ms,
            llm_latency_ms=llm_latency,
            total_latency_ms=total_latency,
            graph_entities_found=prepared.graph_entities_found,
            graph_relationships_found=prepared.graph_relationships_found,
            status="success",
            provider=resolved_prov,
            model=resolved_model,
            usage=usage_dict,
        )
