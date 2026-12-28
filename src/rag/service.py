"""
src/rag/service.py
File use: End-to-end single-paper RAG orchestrator supporting Hybrid RAG, GraphRAG, Redis CAG, and optional Searqon web search.
- CitationItem / WebCitationItem / PaperRAGResponse: Pydantic output schemas for paper & web citations and RAG responses.
- PreparedContext: Container holding prepared [system, user] messages, citations, web_sources, mode_used, router_reason, status, and timing stats.
- PaperRAGService.prepare: Runs indexing, QueryRouter, optional GraphRAG, HybridRetriever, optional Searqon search, and ContextBuilder with optional on_status callbacks.
- PaperRAGService.answer_question: Executes prepare() followed by non-streaming provider.complete() and citation extraction.
"""

import asyncio
from dataclasses import dataclass, field
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.chat.budget import count_tokens, fit_messages, get_context_window
from src.chat.history import build_retrieval_query
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperDocumentModel
from src.engines.searqon_client import SearqonClient, WebSearchResult
from src.providers.base import BaseLLMProvider, ChatMessage
from src.providers.factory import get_llm_provider, get_llm_provider_async
from src.papers.identity import ResolvedPaper, resolve_paper
from src.rag.context_builder import ContextBuilder, build_abstract_only_note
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
    paper_id: Optional[str] = None
    paper_title: Optional[str] = None
    paper_index: int = 1
    evidence_level: str = "full_text"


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
    retrieval_mode: Optional[str] = None
    lexical_reason: Optional[str] = None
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
    paper_ids: List[str] = field(default_factory=list)
    papers: List[Dict[str, Any]] = field(default_factory=list)
    skipped_papers: List[Dict[str, str]] = field(default_factory=list)
    paper_states: List[Dict[str, Any]] = field(default_factory=list)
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
    retrieval_mode: Optional[str] = None
    lexical_reason: Optional[str] = None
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


def _build_abstract_pseudo_chunk(resolved: ResolvedPaper, paper_index: int = 1) -> tuple[Dict[str, Any], str]:
    """Build a single metadata pseudo-chunk for an abstract_only or title_only paper."""
    title = (resolved.title or resolved.canonical_id).strip()
    abs_text = (resolved.abstract or "").strip()
    ev_level = "abstract_only" if len(abs_text) >= 40 else "title_only"

    lines = [title]
    meta_parts: List[str] = []
    if resolved.authors:
        meta_parts.append(", ".join(resolved.authors[:6]))
    if resolved.year:
        meta_parts.append(str(resolved.year))
    if meta_parts:
        lines.append(" · ".join(meta_parts))
    if abs_text:
        lines.append("")
        lines.append(abs_text)

    chunk = {
        "chunk_id": f"{resolved.canonical_id}_abstract",
        "paper_id": resolved.canonical_id,
        "paper_title": title,
        "paper_index": paper_index,
        "chunk_index": 0,
        "content": "\n".join(lines),
        "page_number": 1,
        "section": "Abstract",
        "score": 1.0,
        "vector_score": 1.0,
        "bm25_score": 1.0,
        "retrieval_source": "metadata",
        "fetch_latency_ms": 0.0,
        "evidence_level": ev_level,
    }
    return chunk, ev_level


def _lexical_status_message(lexical_reason: Optional[str], multi: bool = False) -> str:
    if lexical_reason == "model_missing":
        return "Embedding model isn't installed — using keyword search"
    if lexical_reason == "papers_not_embedded":
        return (
            "Papers aren't embedded yet — using keyword search"
            if multi
            else "Paper isn't embedded yet — using keyword search"
        )
    return "Embeddings unavailable — using keyword search"


async def _maybe_schedule_self_heal(paper_ids: List[str], lexical_reason: Optional[str]) -> None:
    if lexical_reason not in ("papers_not_embedded", "model_mismatch") or not paper_ids:
        return
    try:
        from src.rag.embeddings import get_embedding_provider
        from src.rag.reembed import schedule_reembed_paper

        provider = get_embedding_provider()
        if hasattr(provider, "health"):
            health = await provider.health()
            if not health.available:
                return
        for pid in paper_ids:
            schedule_reembed_paper(pid)
    except Exception as exc:
        logger.debug("[PaperRAGService] Self-heal reembed skipped: %s", exc)


async def _maybe_trigger_background_ingest(
    db: AsyncSession,
    resolved: ResolvedPaper,
    workspace_id: Optional[str],
    on_status: Optional[Callable[[str, str], Awaitable[None]]],
) -> Optional[Dict[str, Any]]:
    """Non-blocking chat self-heal: check in-flight job or fire-and-forget enqueue with 30-min cooldown."""
    if str(getattr(settings, "retrieval_mode", "full_text") or "full_text") == "abstract_only":
        return None
    try:
        from src.ingest.runner import get_compact_ingest_info, get_ingest_runner

        runner = get_ingest_runner()
        info = await get_compact_ingest_info(db, resolved.canonical_id)
        if info and info.get("state") in ("queued", "running"):
            label = info.get("stage") or info.get("state")
            await _safe_emit_status(
                on_status,
                "retrieving_paper",
                f"Full text is still being processed ({label})",
            )
            return info

        if await runner.should_auto_ingest(db, resolved.canonical_id):
            hint = {
                "title": resolved.title,
                "doi": resolved.doi,
                "arxiv_id": resolved.arxiv_id,
                "openalex_id": resolved.openalex_id,
                "pdf_url": resolved.pdf_url,
                "abstract": resolved.abstract,
                "authors": resolved.authors,
                "year": resolved.year,
            }
            asyncio.create_task(
                runner.enqueue(
                    resolved.canonical_id,
                    workspace_id=workspace_id,
                    hint_metadata=hint,
                )
            )
            await _safe_emit_status(
                on_status,
                "retrieving_paper",
                "Reading the full paper in the background — answering from the abstract for now",
            )
            return {"state": "queued", "stage": None, "progress": 0, "error_code": None}

        await _safe_emit_status(
            on_status,
            "retrieving_paper",
            "Full text isn't indexed yet — answering from the abstract",
        )
        return info
    except Exception:
        await _safe_emit_status(
            on_status,
            "retrieving_paper",
            "Full text isn't indexed yet — answering from the abstract",
        )
        return None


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

    async def _fetch_paper_title(self, paper_id: str, db: AsyncSession) -> Optional[str]:
        if self.active_cache:
            try:
                cached_paper = await self.active_cache.get_paper(paper_id)
                if cached_paper and cached_paper.get("title"):
                    return cached_paper.get("title")
            except Exception:
                pass
        try:
            doc_stmt = select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id)
            res = await db.execute(doc_stmt)
            if hasattr(res, "scalar_one_or_none"):
                paper_doc = res.scalar_one_or_none()
                if hasattr(paper_doc, "__await__"):
                    paper_doc = await paper_doc
                if paper_doc and hasattr(paper_doc, "title") and isinstance(paper_doc.title, str):
                    return paper_doc.title
        except Exception:
            pass
        return None

    async def prepare(
        self,
        question: str,
        paper_id: Optional[str] = None,
        db: AsyncSession = None,
        top_k: Optional[int] = None,
        mode: str = "auto",
        on_status: Optional[Callable[[str, str], Awaitable[None]]] = None,
        history: Optional[List[ChatMessage]] = None,
        provider_name: Optional[str] = None,
        paper_ids: Optional[List[str]] = None,
        custom_instructions: Optional[str] = None,
        workspace_id: Optional[str] = None,
    ) -> PreparedContext:
        """Prepare grounded RAG context, citations, and routing metadata for 1..5 papers without invoking the LLM."""
        overall_start = time.perf_counter()
        target_ids = list(paper_ids) if paper_ids else ([paper_id] if paper_id else [])
        if not target_ids:
            return PreparedContext(
                paper_id="",
                paper_title=None,
                question=question,
                messages=[],
                mode_used="paper",
                router_reason="paper not found",
                status="paper_not_found",
                overall_start=overall_start,
            )

        is_multi_request = len(target_ids) > 1
        if not is_multi_request:
            single_pid = target_ids[0]
            resolved = await resolve_paper(db, single_pid, workspace_id=workspace_id)
            if resolved is None:
                paper_title = await self._fetch_paper_title(single_pid, db)
                is_indexed = await self.ingestion.ensure_paper_indexed(single_pid, db)
                if not is_indexed and not paper_title:
                    return PreparedContext(
                        paper_id=single_pid,
                        paper_title=paper_title,
                        question=question,
                        messages=[],
                        mode_used="paper",
                        router_reason="paper not found",
                        status="paper_not_found",
                        skipped_papers=[{"paper_id": single_pid, "reason": "Paper not found in library or workspace"}],
                        paper_states=[{"paper_id": single_pid, "state": "missing", "title": ""}],
                        overall_start=overall_start,
                    )
                effective_pid = single_pid
                is_abstract_only = False
            elif resolved.state == "abstract_only" or str(getattr(settings, "retrieval_mode", "full_text") or "full_text") == "abstract_only":
                effective_pid = resolved.canonical_id
                paper_title = resolved.title or effective_pid
                is_abstract_only = True
            else:
                effective_pid = resolved.canonical_id
                paper_title = resolved.title or await self._fetch_paper_title(effective_pid, db)
                is_indexed = await self.ingestion.ensure_paper_indexed(effective_pid, db)
                is_abstract_only = False

            if is_abstract_only:
                pseudo_chunk, ev_level = _build_abstract_pseudo_chunk(resolved, paper_index=1)
                single_ingest_info = await _maybe_trigger_background_ingest(db, resolved, workspace_id, on_status)
                retrieval_query = build_retrieval_query(question, history or [])
                await _safe_emit_status(on_status, "routing", "Routing query...")
                strategy = "metadata"
                graph_evidence = None
                graph_latency = 0.0
                retrieved_chunks = []
                retrieval_latency = 0.0
                retrieval_source = "metadata"
                cache_hit = False
                sqlite_lat = 0.0
                redis_lat = 0.0
                merged_chunks = [pseudo_chunk]
                abstract_only_notes = [build_abstract_only_note(f"'{paper_title}'")]
                single_paper_state = ev_level
                retrieval_mode: Optional[str] = None
                lexical_reason: Optional[str] = None
            else:
                if self.active_cache:
                    try:
                        if not await self.active_cache.is_cached(effective_pid):
                            await self.active_cache.load_paper(effective_pid, db)
                    except Exception:
                        pass

                retrieval_query = build_retrieval_query(question, history or [])
                await _safe_emit_status(on_status, "routing", "Routing query...")
                strategy = self.query_router.route_query(retrieval_query)
                graph_evidence = None
                graph_latency = 0.0
                graph_chunks: List[Dict[str, Any]] = []

                if strategy in ("graph", "both"):
                    await _safe_emit_status(on_status, "reading_graph", "Reading paper knowledge graph...")
                    t_graph = time.perf_counter()
                    try:
                        graph_evidence = await self.graph_retriever.graph_search(paper_id=effective_pid, query=retrieval_query, db=db)
                        graph_chunks = graph_evidence.get("evidence", [])
                    except Exception as e:
                        logger.warning("[PaperRAGService] Graph search note: %s", e)
                    graph_latency = round((time.perf_counter() - t_graph) * 1000, 2)

                retrieved_chunks = []
                retrieval_latency = 0.0
                retrieval_source = "sqlite"
                cache_hit = False
                sqlite_lat = 0.0
                redis_lat = 0.0
                retrieval_mode = None
                lexical_reason = None

                if strategy in ("hybrid", "both") or not graph_chunks:
                    await _safe_emit_status(on_status, "retrieving_paper", "Searching paper chunks...")
                    t_retrieval_start = time.perf_counter()
                    retrieved_chunks = await self.retriever.retrieve(
                        paper_id=effective_pid,
                        query=retrieval_query,
                        db=db,
                        top_k=top_k,
                    )
                    retrieval_latency = round((time.perf_counter() - t_retrieval_start) * 1000, 2)
                    retrieval_mode = getattr(retrieved_chunks, "retrieval_mode", None)
                    lexical_reason = getattr(retrieved_chunks, "lexical_reason", None)
                    if retrieval_mode == "lexical" and lexical_reason:
                        await _safe_emit_status(
                            on_status,
                            "retrieving_paper",
                            _lexical_status_message(lexical_reason, multi=False),
                        )
                        await _maybe_schedule_self_heal([effective_pid], lexical_reason)
                    if retrieved_chunks:
                        retrieval_source = retrieved_chunks[0].get("retrieval_source", "sqlite")
                        fetch_lat = retrieved_chunks[0].get("fetch_latency_ms", 0.0)
                        if retrieval_source in ("redis", "memory"):
                            cache_hit = True
                            redis_lat = fetch_lat
                        else:
                            sqlite_lat = fetch_lat

                merged_chunks = []
                seen_chunk_ids = set()
                for gc in graph_chunks:
                    c_id = gc.get("chunk_id")
                    if c_id not in seen_chunk_ids:
                        seen_chunk_ids.add(c_id)
                        item = dict(gc)
                        item.setdefault("paper_id", effective_pid)
                        item["paper_title"] = paper_title
                        item["paper_index"] = 1
                        item["evidence_level"] = "full_text"
                        merged_chunks.append(item)
                for rc in retrieved_chunks:
                    c_id = rc.get("chunk_id")
                    if c_id not in seen_chunk_ids:
                        seen_chunk_ids.add(c_id)
                        item = dict(rc)
                        item.setdefault("paper_id", effective_pid)
                        item["paper_title"] = paper_title
                        item["paper_index"] = 1
                        item["evidence_level"] = "full_text"
                        merged_chunks.append(item)
                abstract_only_notes = None
                single_paper_state = "full_text"
                try:
                    from src.ingest.runner import get_compact_ingest_info
                    single_ingest_info = await get_compact_ingest_info(db, effective_pid)
                except Exception:
                    single_ingest_info = None

            single_pid = effective_pid
            single_state_entry: Dict[str, Any] = {
                "paper_id": single_pid,
                "state": single_paper_state,
                "title": paper_title or single_pid,
            }
            if single_ingest_info is not None:
                single_state_entry["ingest"] = single_ingest_info
            single_paper_states = [single_state_entry]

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
                        c_data = await self.active_cache.get_paper(single_pid)
                        if c_data:
                            paper_context = c_data
                    except Exception:
                        pass

                generated_query = self.query_router.generate_search_query(retrieval_query, paper_context=paper_context)
                t_web = time.perf_counter()
                try:
                    web_results = await self.searqon_client.search(
                        query=generated_query,
                        paper_id=single_pid,
                        limit=getattr(settings, "web_search_top_k", 5),
                    )
                except Exception as e:
                    logger.warning("[PaperRAGService] Searqon search failed or timed out: %s", e)
                web_search_latency = round((time.perf_counter() - t_web) * 1000, 2)

            graph_entities_found = len(graph_evidence.get("entities", [])) if graph_evidence else 0
            graph_relationships_found = len(graph_evidence.get("relationships", [])) if graph_evidence else 0
            papers_summary = [
                {
                    "paper_id": single_pid,
                    "paper_title": paper_title,
                    "paper_index": 1,
                    "chunks_used": len(merged_chunks),
                }
            ]

            if not merged_chunks and not (graph_evidence and graph_evidence.get("relationships")) and not web_results:
                logger.info("[PaperRAGService] No relevant chunks, graph relationships, or web results found for '%s'", single_pid)
                return PreparedContext(
                    paper_id=single_pid,
                    paper_title=paper_title,
                    question=question,
                    messages=[],
                    citations=[],
                    web_sources=[],
                    paper_ids=[single_pid],
                    papers=papers_summary,
                    skipped_papers=[],
                    mode_used=mode_used,
                    router_reason=router_reason,
                    status="no_relevant_information",
                    external_search_used=False,
                    cache_hit=cache_hit,
                    retrieval_source=retrieval_source,
                    retrieval_strategy=strategy,
                    retrieval_mode=retrieval_mode,
                    lexical_reason=lexical_reason,
                    sqlite_latency_ms=sqlite_lat,
                    redis_latency_ms=redis_lat,
                    retrieval_latency_ms=retrieval_latency,
                    graph_latency_ms=graph_latency,
                    web_search_latency_ms=web_search_latency,
                    overall_start=overall_start,
                    graph_entities_found=graph_entities_found,
                    graph_relationships_found=graph_relationships_found,
                )

            t_ctx_start = time.perf_counter()
            messages = self.context_builder.build_context(
                question=question,
                retrieved_chunks=merged_chunks,
                paper_title=paper_title,
                graph_evidence=graph_evidence,
                web_sources=web_results,
                history=history,
                custom_instructions=custom_instructions,
                abstract_only_notes=abstract_only_notes,
            )
            context_latency = round((time.perf_counter() - t_ctx_start) * 1000, 2)

            raw_citations = self.context_builder.extract_structured_citations(
                "",
                merged_chunks,
                paper_index_map={single_pid: 1},
                paper_title_map={single_pid: paper_title} if paper_title else None,
            )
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
                paper_id=single_pid,
                paper_title=paper_title,
                question=question,
                messages=messages,
                citations=citations,
                web_sources=web_sources,
                paper_ids=[single_pid],
                papers=papers_summary,
                skipped_papers=[],
                paper_states=single_paper_states,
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
                retrieval_mode=retrieval_mode,
                lexical_reason=lexical_reason,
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

        # --- Multi-paper path (N > 1) ---
        sem = asyncio.Semaphore(3)

        async def _index_one(pid: str):
            async with sem:
                try:
                    resolved = await resolve_paper(db, pid, workspace_id=workspace_id)
                    if resolved is None:
                        title = await self._fetch_paper_title(pid, db)
                        ok = await self.ingestion.ensure_paper_indexed(pid, db)
                        if not ok and not title:
                            return pid, None, "Paper not found in library or workspace", "missing", None
                        return pid, title or pid, None, "full_text", None
                    if resolved.state == "abstract_only" or str(getattr(settings, "retrieval_mode", "full_text") or "full_text") == "abstract_only":
                        abs_len = len((resolved.abstract or "").strip())
                        ev_level = "abstract_only" if abs_len >= 40 else "title_only"
                        return resolved.canonical_id, resolved.title or resolved.canonical_id, None, ev_level, resolved
                    eff_pid = resolved.canonical_id
                    ok = await self.ingestion.ensure_paper_indexed(eff_pid, db)
                    if not ok and not resolved.title:
                        return eff_pid, None, "Paper not found in library or workspace", "missing", None
                    return eff_pid, resolved.title or eff_pid, None, "full_text", resolved
                except Exception:
                    return pid, None, "indexing failed", "missing", None

        index_results = await asyncio.gather(*(_index_one(pid) for pid in target_ids))
        usable_papers: List[Dict[str, Any]] = []
        skipped_papers: List[Dict[str, str]] = []
        paper_states: List[Dict[str, Any]] = []
        abstract_resolved_by_id: Dict[str, ResolvedPaper] = {}
        indexed_ids: List[str] = []
        for pid, title, err_reason, p_state, resolved_obj in index_results:
            if err_reason:
                skipped_papers.append({"paper_id": pid, "reason": err_reason})
                paper_states.append({"paper_id": pid, "state": "missing", "title": ""})
            else:
                p_idx = len(usable_papers) + 1
                usable_papers.append({
                    "paper_id": pid,
                    "paper_title": title,
                    "paper_index": p_idx,
                    "state": p_state,
                })
                paper_states.append({"paper_id": pid, "state": p_state, "title": title})
                if p_state in ("abstract_only", "title_only") and resolved_obj is not None:
                    abstract_resolved_by_id[pid] = resolved_obj
                else:
                    indexed_ids.append(pid)

        if not usable_papers:
            return PreparedContext(
                paper_id=target_ids[0],
                paper_title=None,
                question=question,
                messages=[],
                paper_ids=[],
                papers=[],
                skipped_papers=skipped_papers,
                paper_states=paper_states,
                mode_used="paper",
                router_reason="papers not found",
                status="paper_not_found",
                overall_start=overall_start,
            )

        if skipped_papers:
            n_skip = len(skipped_papers)
            await _safe_emit_status(
                on_status,
                "retrieving_paper",
                f"Skipped {n_skip} paper{'s' if n_skip != 1 else ''} (could not be read)",
            )

        if abstract_resolved_by_id:
            n_abs = len(abstract_resolved_by_id)
            await _safe_emit_status(
                on_status,
                "retrieving_paper",
                f"{n_abs} of {len(usable_papers)} papers are abstract-only",
            )

        usable_ids = [p["paper_id"] for p in usable_papers]
        paper_index_map = {p["paper_id"]: p["paper_index"] for p in usable_papers}
        paper_title_map = {p["paper_id"]: p["paper_title"] for p in usable_papers}

        retrieval_query = build_retrieval_query(question, history or [])
        await _safe_emit_status(on_status, "routing", "Routing query...")
        strategy = self.query_router.route_query(retrieval_query)

        graph_evidence: Optional[Dict[str, Any]] = None
        graph_latency = 0.0
        graph_chunks: List[Dict[str, Any]] = []
        combined_relationships: List[Dict[str, Any]] = []
        combined_entities: List[Dict[str, Any]] = []

        if strategy in ("graph", "both") and indexed_ids:
            await _safe_emit_status(on_status, "reading_graph", "Reading paper knowledge graphs...")
            t_graph = time.perf_counter()
            for p_meta in usable_papers:
                pid = p_meta["paper_id"]
                if pid in abstract_resolved_by_id:
                    continue
                try:
                    ge = await self.graph_retriever.graph_search(paper_id=pid, query=retrieval_query, db=db)
                    for r in (ge.get("relationships") or [])[:4]:
                        rel_copy = dict(r)
                        rel_copy["paper_id"] = pid
                        rel_copy["paper_title"] = p_meta["paper_title"]
                        rel_copy["paper_index"] = p_meta["paper_index"]
                        combined_relationships.append(rel_copy)
                    combined_entities.extend(ge.get("entities") or [])
                    for gc in ge.get("evidence") or []:
                        gc_copy = dict(gc)
                        gc_copy["paper_id"] = pid
                        gc_copy["paper_title"] = p_meta["paper_title"]
                        gc_copy["paper_index"] = p_meta["paper_index"]
                        gc_copy["evidence_level"] = "full_text"
                        graph_chunks.append(gc_copy)
                except Exception as e:
                    logger.warning("[PaperRAGService] Graph search note for '%s': %s", pid, e)
            combined_relationships = combined_relationships[:12]
            if combined_relationships or combined_entities:
                graph_evidence = {
                    "entities": combined_entities,
                    "relationships": combined_relationships,
                    "evidence": graph_chunks,
                }
            graph_latency = round((time.perf_counter() - t_graph) * 1000, 2)

        retrieved_chunks: List[Dict[str, Any]] = []
        retrieval_latency = 0.0
        multi_retrieval_mode: Optional[str] = None
        multi_lexical_reason: Optional[str] = None
        if indexed_ids:
            await _safe_emit_status(on_status, "retrieving_paper", f"Searching {len(usable_ids)} papers...")
            t_ret = time.perf_counter()
            multi_top_k = top_k or 8
            if hasattr(self.retriever, "retrieve_multi"):
                retrieved_chunks = await self.retriever.retrieve_multi(
                    paper_ids=indexed_ids,
                    query=retrieval_query,
                    db=db,
                    top_k=multi_top_k,
                    per_paper_cap=4,
                )
                multi_retrieval_mode = getattr(retrieved_chunks, "retrieval_mode", None)
                multi_lexical_reason = getattr(retrieved_chunks, "lexical_reason", None)
            else:
                for pid in indexed_ids:
                    retrieved_chunks.extend(
                        await self.retriever.retrieve(paper_id=pid, query=retrieval_query, db=db, top_k=4)
                    )
                retrieved_chunks = retrieved_chunks[:multi_top_k]
            if multi_retrieval_mode == "lexical" and multi_lexical_reason:
                await _safe_emit_status(
                    on_status,
                    "retrieving_paper",
                    _lexical_status_message(multi_lexical_reason, multi=True),
                )
                await _maybe_schedule_self_heal(indexed_ids, multi_lexical_reason)
            retrieval_latency = round((time.perf_counter() - t_ret) * 1000, 2)

        # Always include exactly one pseudo-chunk per abstract-only/title-only paper
        abstract_chunks: List[Dict[str, Any]] = []
        abstract_only_notes: List[str] = []
        for p_meta in usable_papers:
            pid = p_meta["paper_id"]
            if pid in abstract_resolved_by_id:
                pc, _ = _build_abstract_pseudo_chunk(abstract_resolved_by_id[pid], paper_index=p_meta["paper_index"])
                abstract_chunks.append(pc)
                abstract_only_notes.append(
                    build_abstract_only_note(
                        f"P{p_meta['paper_index']} ('{p_meta['paper_title']}')",
                        n=str(p_meta["paper_index"]),
                    )
                )

        merged_chunks: List[Dict[str, Any]] = []
        seen_chunk_ids = set()
        for c in abstract_chunks:
            seen_chunk_ids.add(c["chunk_id"])
            merged_chunks.append(c)
        for src_list in (retrieved_chunks, graph_chunks):
            for c in src_list:
                c_id = c.get("chunk_id")
                if c_id in seen_chunk_ids:
                    continue
                seen_chunk_ids.add(c_id)
                pid = c.get("paper_id")
                item = dict(c)
                item["paper_title"] = paper_title_map.get(pid, item.get("paper_title"))
                item["paper_index"] = paper_index_map.get(pid, item.get("paper_index", 1))
                item.setdefault("evidence_level", "full_text")
                merged_chunks.append(item)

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

        if len(merged_chunks) == 0 and "no paper chunks found" in router_reason:
            router_reason = f"no chunks found across {len(usable_ids)} papers"

        mode_used = "research" if should_search_web else "paper"
        web_results: List[WebSearchResult] = []
        web_search_latency = 0.0
        generated_query = None

        if should_search_web:
            await _safe_emit_status(on_status, "searching_web", "Searching recent external literature...")
            titles_snippet = "; ".join(
                (p["paper_title"] or "")[:60] for p in usable_papers[:3] if p.get("paper_title")
            )
            base_web_q = self.query_router.generate_search_query(retrieval_query, paper_context={"title": usable_papers[0]["paper_title"]})
            generated_query = f"{base_web_q} ({titles_snippet})".strip() if titles_snippet else base_web_q
            t_web = time.perf_counter()
            try:
                web_results = await self.searqon_client.search(
                    query=generated_query,
                    paper_id=usable_ids[0],
                    limit=getattr(settings, "web_search_top_k", 5),
                )
            except Exception as e:
                logger.warning("[PaperRAGService] Searqon search failed or timed out: %s", e)
            web_search_latency = round((time.perf_counter() - t_web) * 1000, 2)

        chunks_per_paper: Dict[str, int] = {}
        for c in merged_chunks:
            pid = c.get("paper_id")
            if pid:
                chunks_per_paper[pid] = chunks_per_paper.get(pid, 0) + 1
        papers_summary = [
            {
                "paper_id": p["paper_id"],
                "paper_title": p["paper_title"],
                "paper_index": p["paper_index"],
                "chunks_used": chunks_per_paper.get(p["paper_id"], 0),
            }
            for p in usable_papers
        ]

        graph_entities_found = len(combined_entities)
        graph_relationships_found = len(combined_relationships)

        if not merged_chunks and not combined_relationships and not web_results:
            return PreparedContext(
                paper_id=usable_ids[0],
                paper_title=usable_papers[0]["paper_title"],
                question=question,
                messages=[],
                citations=[],
                web_sources=[],
                paper_ids=usable_ids,
                papers=papers_summary,
                skipped_papers=skipped_papers,
                mode_used=mode_used,
                router_reason=router_reason,
                status="no_relevant_information",
                external_search_used=False,
                retrieval_strategy=strategy,
                retrieval_mode=multi_retrieval_mode,
                lexical_reason=multi_lexical_reason,
                retrieval_latency_ms=retrieval_latency,
                graph_latency_ms=graph_latency,
                web_search_latency_ms=web_search_latency,
                overall_start=overall_start,
                graph_entities_found=graph_entities_found,
                graph_relationships_found=graph_relationships_found,
            )

        t_ctx_start = time.perf_counter()
        messages = self.context_builder.build_context(
            question=question,
            retrieved_chunks=merged_chunks,
            paper_title=usable_papers[0]["paper_title"],
            graph_evidence=graph_evidence,
            web_sources=web_results,
            history=history,
            papers_meta=usable_papers,
            custom_instructions=custom_instructions,
            abstract_only_notes=abstract_only_notes or None,
        )
        context_latency = round((time.perf_counter() - t_ctx_start) * 1000, 2)

        raw_citations = self.context_builder.extract_structured_citations(
            "",
            merged_chunks,
            paper_index_map=paper_index_map,
            paper_title_map=paper_title_map,
        )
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
            paper_id=usable_ids[0],
            paper_title=usable_papers[0]["paper_title"],
            question=question,
            messages=messages,
            citations=citations,
            web_sources=web_sources,
            paper_ids=usable_ids,
            papers=papers_summary,
            skipped_papers=skipped_papers,
            paper_states=paper_states,
            mode_used=mode_used,
            router_reason=router_reason,
            status="success",
            external_search_used=bool(web_results),
            merged_chunks=merged_chunks,
            web_results=web_results,
            generated_query=generated_query,
            retrieval_strategy=strategy,
            retrieval_mode=multi_retrieval_mode,
            lexical_reason=multi_lexical_reason,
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
        custom_instructions: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        workspace_id: Optional[str] = None,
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
            custom_instructions=custom_instructions,
            workspace_id=workspace_id,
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
        window = get_context_window(provider_name, llm_model)
        reserve_output = min(max_tokens, max(16, window // 2)) if max_tokens is not None else min(2048, window // 4)
        fitted_messages, budget_report = fit_messages(prepared.messages, window, reserve_output)
        call_kwargs: Dict[str, Any] = {}
        if temperature is not None:
            call_kwargs["temperature"] = temperature
        if max_tokens is not None:
            max_allowed = max(16, window - budget_report["prompt_tokens_est"] - 256)
            call_kwargs["max_tokens"] = min(int(max_tokens), max_allowed)
        reported_usage = None
        try:
            if isinstance(provider, BaseLLMProvider):
                raw_reply, reported_usage = await provider.complete_ex(fitted_messages, model=llm_model, **call_kwargs)
            else:
                raw_reply = await provider.complete(fitted_messages, model=llm_model, **call_kwargs)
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
            pt = sum(count_tokens(m.content or "") for m in fitted_messages)
            ct = count_tokens(raw_reply or "")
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
