"""
src/rag/retriever.py
File use: Fast hybrid semantic + BM25 retriever backed by immutable numpy PaperIndex cache (with reference scorer preserved for equivalence tests).
- BM25Ranker: Exact Lucene-style BM25 scorer using shared tokenizer and k1=1.5, b=0.75.
- cosine_similarity: Pure-Python cosine helper (raises ValueError on dimension mismatch).
- HybridRetriever.retrieve / retrieve_multi: Matrix dot-product vector scoring + shared-IDF precomputed BM25 over cached PaperIndex.
- HybridRetriever.retrieve_reference / retrieve_multi_reference: Original pure-Python implementation kept exclusively for equivalence testing.
"""

from contextlib import AsyncExitStack
import math
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperChunkModel
from src.rag.embeddings import BaseEmbeddingProvider, EmbeddingUnavailable, get_embedding_provider
from src.rag.index_cache import (
    PaperIndex,
    PaperIndexCache,
    get_index_cache,
    tokenize_for_bm25,
)

MIN_VECTOR_COVERAGE = 0.95
LEGACY_UNVERIFIED_MODEL = "legacy-unverified"


class RetrievalResult(list):
    """List of scored chunk dicts carrying honest retrieval_mode and lexical_reason metadata."""

    def __init__(
        self,
        items=(),
        *,
        retrieval_mode: str = "hybrid",
        lexical_reason: Optional[str] = None,
        timings: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(items)
        self.retrieval_mode = retrieval_mode
        self.lexical_reason = lexical_reason
        self.timings: Dict[str, Any] = dict(timings) if timings else {}


class BM25Ranker:
    """Lightweight in-memory BM25 ranker for chunk keyword relevance."""

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b

    def tokenize(self, text: str) -> List[str]:
        return tokenize_for_bm25(text)

    def score_corpus(self, query: str, documents: List[str]) -> List[float]:
        q_tokens = self.tokenize(query)
        if not q_tokens or not documents:
            return [0.0] * len(documents)

        doc_tokens = [self.tokenize(d) for d in documents]
        N = len(documents)
        doc_lens = [len(dt) for dt in doc_tokens]
        avgdl = sum(doc_lens) / max(1, N)

        df = {}
        for qt in set(q_tokens):
            df[qt] = sum(1 for dt in doc_tokens if qt in dt)

        scores = []
        for i, dt in enumerate(doc_tokens):
            score = 0.0
            dl = doc_lens[i]
            tf_map: Dict[str, int] = {}
            for t in dt:
                tf_map[t] = tf_map.get(t, 0) + 1

            for qt in q_tokens:
                if qt not in tf_map:
                    continue
                tf = tf_map[qt]
                doc_freq = df.get(qt, 0)
                idf = math.log(1 + (N - doc_freq + 0.5) / (doc_freq + 0.5))
                denom = tf + self.k1 * (1 - self.b + self.b * (dl / max(1.0, avgdl)))
                score += idf * (tf * (self.k1 + 1)) / max(0.001, denom)
            scores.append(score)

        return scores

    def score_precomputed(
        self,
        q_tokens: List[str],
        tfs: List[Dict[str, int]],
        lens: List[int],
        df_union: Dict[str, int],
        n_docs: int,
        avgdl: float,
    ) -> List[float]:
        """Exact same BM25 formula using precomputed per-doc TF maps, lengths, and summed DF."""
        if not q_tokens or n_docs == 0:
            return [0.0] * n_docs

        eff_avgdl = max(1.0, avgdl)
        k1 = self.k1
        b = self.b
        k1_plus_1 = k1 + 1.0
        idf_map: Dict[str, float] = {}
        for qt in set(q_tokens):
            doc_freq = df_union.get(qt, 0)
            idf_map[qt] = math.log(1 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))

        scores = [0.0] * n_docs
        for i in range(n_docs):
            tf_map = tfs[i]
            dl = lens[i]
            s = 0.0
            for qt in q_tokens:
                tf = tf_map.get(qt)
                if not tf:
                    continue
                denom = tf + k1 * (1.0 - b + b * (dl / eff_avgdl))
                s += idf_map[qt] * (tf * k1_plus_1) / max(0.001, denom)
            scores[i] = s
        return scores


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Calculate cosine similarity between two float vectors. Raises ValueError on dimension mismatch."""
    if not vec_a or not vec_b:
        return 0.0
    if len(vec_a) != len(vec_b):
        raise ValueError(f"Vector dimension mismatch: {len(vec_a)} vs {len(vec_b)}")
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        dot += a * b
        norm_a += a * a
        norm_b += b * b
    if norm_a <= 0 or norm_b <= 0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def _normalize_query_vec(query_vec: List[float]) -> Tuple[np.ndarray, float]:
    q = np.asarray(query_vec, dtype=np.float32)
    norm = float(np.linalg.norm(q))
    if norm > 0.0:
        q = q / norm
    return q, norm


class HybridRetriever:
    """Fast hybrid vector + BM25 retriever using immutable PaperIndex cache with binary Redis support."""

    def __init__(
        self,
        embedding_provider: Optional[BaseEmbeddingProvider] = None,
        active_cache: Optional[Any] = None,
        index_cache: Optional[PaperIndexCache] = None,
        vector_weight: float = 0.6,
        bm25_weight: float = 0.4,
    ):
        self.embedding_provider = embedding_provider or get_embedding_provider()
        if active_cache is not None:
            self.active_cache = active_cache
        else:
            from src.rag.active_cache import get_active_paper_cache
            self.active_cache = get_active_paper_cache()
        self.index_cache = index_cache if index_cache is not None else get_index_cache()
        self.vector_weight = vector_weight
        self.bm25_weight = bm25_weight
        self.bm25 = BM25Ranker()

    def _provider_model_name(self) -> Optional[str]:
        m = getattr(self.embedding_provider, "model", None) or getattr(self.embedding_provider, "model_name", None)
        return m if isinstance(m, str) and m else None

    async def _embed_query_safe(self, query: str) -> Tuple[Optional[List[float]], Optional[str]]:
        if hasattr(self.embedding_provider, "health") and callable(self.embedding_provider.health):
            try:
                health = await self.embedding_provider.health()
                if not getattr(health, "available", True):
                    err = getattr(health, "last_error", None) or {}
                    reason = err.get("reason") if isinstance(err, dict) else None
                    return None, "model_missing" if reason == "model_missing" else "embedder_unavailable"
            except EmbeddingUnavailable as exc:
                return None, "model_missing" if exc.reason == "model_missing" else "embedder_unavailable"
            except Exception:
                pass

        try:
            vec = await self.embedding_provider.embed_text(query)
            if not isinstance(vec, list) or not vec:
                return None, "embedder_unavailable"
            return vec, None
        except EmbeddingUnavailable as exc:
            return None, "model_missing" if exc.reason == "model_missing" else "embedder_unavailable"

    def _assess_index_eligibility(
        self,
        indexes: List[PaperIndex],
        query_vec: Optional[List[float]],
        provider_model: Optional[str],
    ) -> Tuple[bool, Optional[str]]:
        """Enforce the exact I2 eligibility rules (>=95% eligible per paper, else whole request lexical)."""
        if query_vec is None:
            return False, None

        q_dim = len(query_vec)
        missing = 0
        wrong_model = 0
        wrong_dim = 0
        all_papers_ok = True
        has_non_legacy_mismatch = False

        for idx in indexes:
            n = len(idx.chunks)
            if n == 0:
                continue
            eligible_cnt = 0
            for i in range(n):
                c_model = idx.chunk_models[i]
                c_dim = idx.chunk_dims[i]
                if not idx.eligible[i]:
                    if c_dim == 0:
                        missing += 1
                    elif c_model == LEGACY_UNVERIFIED_MODEL or c_model is None:
                        wrong_model += 1
                    elif provider_model and c_model != provider_model:
                        wrong_model += 1
                        has_non_legacy_mismatch = True
                    elif c_dim != q_dim:
                        wrong_dim += 1
                    continue
                if c_dim != q_dim or idx.dim != q_dim:
                    wrong_dim += 1
                    continue
                eligible_cnt += 1
            if (eligible_cnt / n) < MIN_VECTOR_COVERAGE:
                all_papers_ok = False

        if missing or wrong_model or wrong_dim:
            logger.warning(
                "[HybridRetriever] Ineligible chunk vectors (missing=%d, wrong_model=%d, wrong_dim=%d, model=%s) — mode=%s",
                missing,
                wrong_model,
                wrong_dim,
                provider_model,
                "hybrid" if all_papers_ok else "lexical",
            )

        if all_papers_ok:
            return True, None
        if wrong_dim > 0 or has_non_legacy_mismatch:
            return False, "model_mismatch"
        return False, "papers_not_embedded"

    def _assess_vector_eligibility(
        self,
        chunks_by_paper: Dict[str, List[Dict[str, Any]]],
        query_vec: Optional[List[float]],
        provider_model: Optional[str],
    ) -> Tuple[bool, Optional[str]]:
        if query_vec is None:
            return False, None

        q_dim = len(query_vec)
        missing = 0
        wrong_model = 0
        wrong_dim = 0
        all_papers_ok = True

        for _, p_chunks in chunks_by_paper.items():
            if not p_chunks:
                continue
            eligible = 0
            for c in p_chunks:
                vec = c.get("embedding_json")
                c_model = c.get("embedding_model")
                if not vec or not isinstance(vec, list):
                    missing += 1
                    continue
                if c_model == LEGACY_UNVERIFIED_MODEL or (provider_model and c_model != provider_model) or c_model is None:
                    wrong_model += 1
                    continue
                if len(vec) != q_dim:
                    wrong_dim += 1
                    continue
                eligible += 1
            if (eligible / len(p_chunks)) < MIN_VECTOR_COVERAGE:
                all_papers_ok = False

        if missing or wrong_model or wrong_dim:
            logger.warning(
                "[HybridRetriever] Ineligible chunk vectors (missing=%d, wrong_model=%d, wrong_dim=%d, model=%s) — mode=%s",
                missing,
                wrong_model,
                wrong_dim,
                provider_model,
                "hybrid" if all_papers_ok else "lexical",
            )

        if all_papers_ok:
            return True, None
        if wrong_model > 0 or wrong_dim > 0:
            return False, "model_mismatch" if wrong_dim > 0 or (
                wrong_model > 0 and any(
                    c.get("embedding_model") not in (None, LEGACY_UNVERIFIED_MODEL, provider_model)
                    for pcs in chunks_by_paper.values()
                    for c in pcs
                )
            ) else "papers_not_embedded"
        return False, "papers_not_embedded"

    async def _load_chunks_for_paper(
        self, paper_id: str, db: AsyncSession
    ) -> Tuple[List[Dict[str, Any]], str, float]:
        t_fetch = time.perf_counter()
        retrieval_source = "sqlite"
        chunks_list: List[Dict[str, Any]] = []

        if self.active_cache:
            try:
                cached_chunks = await self.active_cache.get_chunks(paper_id)
                if cached_chunks:
                    retrieval_source = "redis"
                    chunks_list = cached_chunks
            except Exception as e:
                logger.warning("[HybridRetriever] Redis fetch exception: %s", e)

        if not chunks_list:
            stmt = (
                select(PaperChunkModel)
                .where(PaperChunkModel.paper_id == paper_id)
                .order_by(PaperChunkModel.chunk_index)
            )
            res = await db.execute(stmt)
            db_chunks = res.scalars().all()
            chunks_list = [
                {
                    "chunk_id": c.id,
                    "paper_id": c.paper_id,
                    "chunk_index": c.chunk_index,
                    "content": c.content,
                    "page_number": c.page_number,
                    "section": c.section,
                    "token_count": c.token_count,
                    "embedding_json": c.embedding_json,
                    "embedding_model": getattr(c, "embedding_model", None),
                    "embedding_dim": getattr(c, "embedding_dim", None),
                    "metadata": c.metadata_json or {},
                }
                for c in db_chunks
            ]

        fetch_latency = round((time.perf_counter() - t_fetch) * 1000, 2)
        return chunks_list, retrieval_source, fetch_latency

    async def retrieve(
        self,
        paper_id: str,
        query: str,
        db: AsyncSession,
        top_k: Optional[int] = None,
    ) -> RetrievalResult:
        """Fast single-paper retrieval using immutable PaperIndex (numpy matrix + precomputed BM25)."""
        t_total = time.perf_counter()
        limit = top_k or getattr(settings, "rag_top_k", 5)
        provider_model = self._provider_model_name()

        t_load = time.perf_counter()
        hits_before = self.index_cache.hits
        async with self.index_cache.acquire(
            paper_id,
            db,
            provider_model=provider_model,
            active_cache=self.active_cache if self.active_cache is not False else None,
        ) as idx:
            load_ms = round((time.perf_counter() - t_load) * 1000, 2)
            cache_src = "memory" if self.index_cache.hits > hits_before else idx.source
            n = len(idx.chunks)
            if n == 0:
                logger.info("[HybridRetriever] No chunks found for paper_id='%s'", paper_id)
                return RetrievalResult([], retrieval_mode="lexical", lexical_reason="papers_not_embedded")

            query_vec, embed_reason = await self._embed_query_safe(query)
            use_hybrid, elig_reason = self._assess_index_eligibility([idx], query_vec, provider_model)
            retrieval_mode = "hybrid" if use_hybrid else "lexical"
            lexical_reason = None if use_hybrid else (embed_reason or elig_reason)

            t_vec = time.perf_counter()
            if use_hybrid and query_vec is not None and idx.dim == len(query_vec):
                q_norm, _ = _normalize_query_vec(query_vec)
                raw_cos = idx.matrix @ q_norm
                raw_cos = np.where(idx.eligible, np.maximum(0.0, raw_cos), 0.0)
                max_vec = float(raw_cos.max()) if n > 0 else 0.0
                norm_vec_arr = (raw_cos / max_vec) if max_vec > 0.0 else np.zeros(n, dtype=np.float32)
            else:
                norm_vec_arr = np.zeros(n, dtype=np.float32)
            vec_ms = round((time.perf_counter() - t_vec) * 1000, 2)

            t_bm25 = time.perf_counter()
            q_tokens = self.bm25.tokenize(query)
            avgdl = idx.bm25_total_len / max(1, n)
            bm25_raw = self.bm25.score_precomputed(q_tokens, list(idx.bm25_tfs), list(idx.bm25_lens), idx.bm25_df, n, avgdl)
            max_bm25 = max(bm25_raw) if bm25_raw else 0.0
            bm25_ms = round((time.perf_counter() - t_bm25) * 1000, 2)

            scored_items: List[Dict[str, Any]] = []
            for i in range(n):
                c = idx.chunks[i]
                norm_vec = float(norm_vec_arr[i])
                norm_bm25 = (bm25_raw[i] / max_bm25) if max_bm25 > 0.0 else 0.0
                combined = ((self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)) if use_hybrid else norm_bm25
                scored_items.append({
                    "chunk_id": c["chunk_id"],
                    "paper_id": c["paper_id"],
                    "chunk_index": c["chunk_index"],
                    "content": c["content"],
                    "page_number": c["page_number"],
                    "section": c["section"],
                    "score": round(combined, 4),
                    "vector_score": round(norm_vec, 4),
                    "bm25_score": round(norm_bm25, 4),
                    "retrieval_source": cache_src,
                    "fetch_latency_ms": load_ms,
                })

            scored_items.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))
            total_ms = round((time.perf_counter() - t_total) * 1000, 2)
            req_timings = {
                "redis_text_ms": float(idx.timings.get("redis_text_ms", 0.0)) if cache_src != "memory" else 0.0,
                "redis_binary_ms": float(idx.timings.get("redis_binary_ms", 0.0)) if cache_src != "memory" else 0.0,
                "db_load_ms": float(idx.timings.get("db_load_ms", 0.0)) if cache_src != "memory" else 0.0,
                "blob_to_numpy_ms": float(idx.timings.get("blob_to_numpy_ms", 0.0)) if cache_src != "memory" else 0.0,
                "normalize_ms": float(idx.timings.get("normalize_ms", 0.0)) if cache_src != "memory" else 0.0,
                "tokenize_bm25_build_ms": float(idx.timings.get("tokenize_bm25_build_ms", 0.0)) if cache_src != "memory" else 0.0,
                "vector_score_ms": vec_ms,
                "bm25_score_ms": bm25_ms,
                "merge_ms": 0.0,
                "load_ms": load_ms,
                "total_ms": total_ms,
                "source": cache_src,
            }
            logger.debug("[HybridRetriever] timings=%s", req_timings)
            logger.info(
                "[HybridRetriever] mode=%s papers=1 chunks=%d src=%s (load=%.2fms vec=%.2fms bm25=%.2fms total=%.2fms)",
                retrieval_mode,
                n,
                cache_src,
                load_ms,
                vec_ms,
                bm25_ms,
                total_ms,
            )
            return RetrievalResult(scored_items[:limit], retrieval_mode=retrieval_mode, lexical_reason=lexical_reason, timings=req_timings)

    async def retrieve_multi(
        self,
        paper_ids: List[str],
        query: str,
        db: AsyncSession,
        top_k: int = 8,
        per_paper_cap: int = 4,
        max_chunks: int = 20000,
    ) -> RetrievalResult:
        """Fast multi-paper retrieval with matrix dot-product per paper and shared-IDF precomputed BM25."""
        t_total = time.perf_counter()
        provider_model = self._provider_model_name()

        t_load = time.perf_counter()
        cache_hits: Dict[str, int] = {"memory": 0, "redis": 0, "sqlite": 0}
        async with AsyncExitStack() as stack:
            indexes: List[PaperIndex] = []
            for pid in paper_ids:
                hb = self.index_cache.hits
                idx = await stack.enter_async_context(
                    self.index_cache.acquire(
                        pid,
                        db,
                        provider_model=provider_model,
                        active_cache=self.active_cache if self.active_cache is not False else None,
                    )
                )
                src = "memory" if self.index_cache.hits > hb else idx.source
                cache_hits[src] = cache_hits.get(src, 0) + 1
                if len(idx.chunks) > 0:
                    indexes.append(idx)
            load_ms = round((time.perf_counter() - t_load) * 1000, 2)

            if not indexes:
                return RetrievalResult([], retrieval_mode="lexical", lexical_reason="papers_not_embedded")

            query_vec, embed_reason = await self._embed_query_safe(query)
            use_hybrid, elig_reason = self._assess_index_eligibility(indexes, query_vec, provider_model)
            retrieval_mode = "hybrid" if use_hybrid else "lexical"
            lexical_reason = None if use_hybrid else (embed_reason or elig_reason)

            # Vector scoring per paper (never copies/concatenates matrices)
            t_vec = time.perf_counter()
            cos_parts: List[np.ndarray] = []
            q_norm: Optional[np.ndarray] = None
            if use_hybrid and query_vec is not None:
                q_norm, _ = _normalize_query_vec(query_vec)
            for idx in indexes:
                n_p = len(idx.chunks)
                if use_hybrid and q_norm is not None and idx.dim == q_norm.size:
                    scores_p = idx.matrix @ q_norm
                    scores_p = np.where(idx.eligible, np.maximum(0.0, scores_p), 0.0)
                    cos_parts.append(scores_p.astype(np.float32, copy=False))
                else:
                    cos_parts.append(np.zeros(n_p, dtype=np.float32))
            cos_all = np.concatenate(cos_parts) if cos_parts else np.zeros(0, dtype=np.float32)
            vec_ms = round((time.perf_counter() - t_vec) * 1000, 2)

            # Flatten metadata/BM25 references (no vector copying)
            flat_chunks: List[Dict[str, Any]] = []
            flat_tfs: List[Dict[str, int]] = []
            flat_lens: List[int] = []
            flat_srcs: List[str] = []
            for idx in indexes:
                flat_chunks.extend(idx.chunks)
                flat_tfs.extend(idx.bm25_tfs)
                flat_lens.extend(idx.bm25_lens)
                flat_srcs.extend([idx.source] * len(idx.chunks))

            total_chunks = len(flat_chunks)

            # Keep exact 20,000-chunk pre-filter semantics
            if total_chunks > max_chunks:
                logger.warning(
                    "[HybridRetriever] Multi-paper chunk count (%d) exceeds %d; capping before BM25",
                    total_chunks,
                    max_chunks,
                )
                if use_hybrid:
                    order = sorted(
                        range(total_chunks),
                        key=lambda i: (-float(cos_all[i]), str(flat_chunks[i]["chunk_id"])),
                    )[:max_chunks]
                else:
                    order = list(range(max_chunks))
                flat_chunks = [flat_chunks[i] for i in order]
                flat_tfs = [flat_tfs[i] for i in order]
                flat_lens = [flat_lens[i] for i in order]
                flat_srcs = [flat_srcs[i] for i in order]
                cos_all = cos_all[order]
                n_union = len(flat_chunks)
                df_union: Dict[str, int] = {}
                for tf in flat_tfs:
                    for term in tf.keys():
                        df_union[term] = df_union.get(term, 0) + 1
                avgdl_union = sum(flat_lens) / max(1, n_union)
            else:
                n_union = total_chunks
                avgdl_union = sum(idx.bm25_total_len for idx in indexes) / max(1, n_union)
                df_union = {}
                q_tokens_tmp = self.bm25.tokenize(query)
                for qt in set(q_tokens_tmp):
                    df_union[qt] = sum(idx.bm25_df.get(qt, 0) for idx in indexes)

            t_bm25 = time.perf_counter()
            q_tokens = self.bm25.tokenize(query)
            bm25_raw = self.bm25.score_precomputed(q_tokens, flat_tfs, flat_lens, df_union, n_union, avgdl_union)
            bm25_ms = round((time.perf_counter() - t_bm25) * 1000, 2)

            max_vec = float(cos_all.max()) if n_union > 0 else 0.0
            max_bm25 = max(bm25_raw) if bm25_raw else 0.0

            scored_items: List[Dict[str, Any]] = []
            for i in range(n_union):
                c = flat_chunks[i]
                norm_vec = (float(cos_all[i]) / max_vec) if (use_hybrid and max_vec > 0.0) else 0.0
                norm_bm25 = (bm25_raw[i] / max_bm25) if max_bm25 > 0.0 else 0.0
                combined = ((self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)) if use_hybrid else norm_bm25
                scored_items.append({
                    "chunk_id": c["chunk_id"],
                    "paper_id": c["paper_id"],
                    "chunk_index": c["chunk_index"],
                    "content": c["content"],
                    "page_number": c["page_number"],
                    "section": c["section"],
                    "score": round(combined, 4),
                    "vector_score": round(norm_vec, 4),
                    "bm25_score": round(norm_bm25, 4),
                    "retrieval_source": flat_srcs[i],
                    "fetch_latency_ms": load_ms,
                })

            t_merge = time.perf_counter()
            selected = _apply_multi_paper_selection(scored_items, top_k=top_k, per_paper_cap=per_paper_cap)
            merge_ms = round((time.perf_counter() - t_merge) * 1000, 2)
            total_ms = round((time.perf_counter() - t_total) * 1000, 2)
            built_idxs = [idx for idx in indexes if idx.source != "memory"] if cache_hits.get("memory", 0) < len(indexes) else []
            req_timings = {
                "redis_text_ms": round(sum(float(i.timings.get("redis_text_ms", 0.0)) for i in built_idxs), 3),
                "redis_binary_ms": round(sum(float(i.timings.get("redis_binary_ms", 0.0)) for i in built_idxs), 3),
                "db_load_ms": round(sum(float(i.timings.get("db_load_ms", 0.0)) for i in built_idxs), 3),
                "blob_to_numpy_ms": round(sum(float(i.timings.get("blob_to_numpy_ms", 0.0)) for i in built_idxs), 3),
                "normalize_ms": round(sum(float(i.timings.get("normalize_ms", 0.0)) for i in built_idxs), 3),
                "tokenize_bm25_build_ms": round(sum(float(i.timings.get("tokenize_bm25_build_ms", 0.0)) for i in built_idxs), 3),
                "vector_score_ms": vec_ms,
                "bm25_score_ms": bm25_ms,
                "merge_ms": merge_ms,
                "load_ms": load_ms,
                "total_ms": total_ms,
                "hits": dict(cache_hits),
            }
            logger.debug("[HybridRetriever] timings=%s", req_timings)
            logger.info(
                "[HybridRetriever] mode=%s papers=%d chunks=%d hits=%s (load=%.2fms vec=%.2fms bm25=%.2fms total=%.2fms selected=%d)",
                retrieval_mode,
                len(indexes),
                n_union,
                cache_hits,
                load_ms,
                vec_ms,
                bm25_ms,
                total_ms,
                len(selected),
            )
            return RetrievalResult(selected, retrieval_mode=retrieval_mode, lexical_reason=lexical_reason, timings=req_timings)

    # ---------- Pure-Python Reference Implementations (equivalence tests ONLY) ----------
    async def retrieve_reference(
        self,
        paper_id: str,
        query: str,
        db: AsyncSession,
        top_k: Optional[int] = None,
    ) -> RetrievalResult:
        """Original pure-Python single-paper scorer kept solely for equivalence tests."""
        limit = top_k or getattr(settings, "rag_top_k", 5)
        chunks_list, retrieval_source, fetch_latency = await self._load_chunks_for_paper(paper_id, db)
        if not chunks_list:
            return RetrievalResult([], retrieval_mode="lexical", lexical_reason="papers_not_embedded")

        query_vec, embed_reason = await self._embed_query_safe(query)
        provider_model = self._provider_model_name()
        use_hybrid, elig_reason = self._assess_vector_eligibility({paper_id: chunks_list}, query_vec, provider_model)
        retrieval_mode = "hybrid" if use_hybrid else "lexical"
        lexical_reason = None if use_hybrid else (embed_reason or elig_reason)

        vector_scores: List[float] = []
        if use_hybrid and query_vec is not None:
            for c in chunks_list:
                chunk_vec = c.get("embedding_json")
                c_model = c.get("embedding_model")
                if chunk_vec and isinstance(chunk_vec, list) and c_model == provider_model and c_model != LEGACY_UNVERIFIED_MODEL and len(chunk_vec) == len(query_vec):
                    vector_scores.append(max(0.0, cosine_similarity(query_vec, chunk_vec)))
                else:
                    vector_scores.append(0.0)
        else:
            vector_scores = [0.0] * len(chunks_list)

        bm25_raw = self.bm25.score_corpus(query, [c.get("content", "") for c in chunks_list])
        max_vec = max(vector_scores) if vector_scores else 0.0
        max_bm25 = max(bm25_raw) if bm25_raw else 0.0

        scored_items = []
        for i, chunk in enumerate(chunks_list):
            norm_vec = (vector_scores[i] / max_vec) if (use_hybrid and max_vec > 0) else 0.0
            norm_bm25 = (bm25_raw[i] / max_bm25) if max_bm25 > 0 else 0.0
            combined = ((self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)) if use_hybrid else norm_bm25
            scored_items.append({
                "chunk_id": chunk.get("chunk_id", f"{paper_id}_c{i}"),
                "paper_id": chunk.get("paper_id", paper_id),
                "chunk_index": chunk.get("chunk_index", i),
                "content": chunk.get("content", ""),
                "page_number": chunk.get("page_number", 1),
                "section": chunk.get("section", "General"),
                "score": round(combined, 4),
                "vector_score": round(norm_vec, 4),
                "bm25_score": round(norm_bm25, 4),
                "retrieval_source": retrieval_source,
                "fetch_latency_ms": fetch_latency,
            })

        scored_items.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))
        return RetrievalResult(scored_items[:limit], retrieval_mode=retrieval_mode, lexical_reason=lexical_reason)

    async def retrieve_multi_reference(
        self,
        paper_ids: List[str],
        query: str,
        db: AsyncSession,
        top_k: int = 8,
        per_paper_cap: int = 4,
        max_chunks: int = 20000,
    ) -> RetrievalResult:
        """Original pure-Python multi-paper scorer kept solely for equivalence tests."""
        all_chunks: List[Dict[str, Any]] = []
        chunks_by_paper: Dict[str, List[Dict[str, Any]]] = {}
        for pid in paper_ids:
            p_chunks, src, lat = await self._load_chunks_for_paper(pid, db)
            chunks_by_paper[pid] = p_chunks
            for c in p_chunks:
                item = dict(c)
                item["paper_id"] = item.get("paper_id") or pid
                item["_retrieval_source"] = src
                item["_fetch_latency_ms"] = lat
                all_chunks.append(item)

        if not all_chunks:
            return RetrievalResult([], retrieval_mode="lexical", lexical_reason="papers_not_embedded")

        query_vec, embed_reason = await self._embed_query_safe(query)
        provider_model = self._provider_model_name()
        use_hybrid, elig_reason = self._assess_vector_eligibility(chunks_by_paper, query_vec, provider_model)
        retrieval_mode = "hybrid" if use_hybrid else "lexical"
        lexical_reason = None if use_hybrid else (embed_reason or elig_reason)

        cos_scores: List[float] = []
        if use_hybrid and query_vec is not None:
            for c in all_chunks:
                chunk_vec = c.get("embedding_json")
                c_model = c.get("embedding_model")
                if chunk_vec and isinstance(chunk_vec, list) and c_model == provider_model and c_model != LEGACY_UNVERIFIED_MODEL and len(chunk_vec) == len(query_vec):
                    cos_scores.append(max(0.0, cosine_similarity(query_vec, chunk_vec)))
                else:
                    cos_scores.append(0.0)
        else:
            cos_scores = [0.0] * len(all_chunks)

        if len(all_chunks) > max_chunks:
            if use_hybrid:
                paired = sorted(zip(all_chunks, cos_scores), key=lambda x: (-x[1], str(x[0].get("chunk_id", ""))))[:max_chunks]
                all_chunks = [p[0] for p in paired]
                cos_scores = [p[1] for p in paired]
            else:
                all_chunks = all_chunks[:max_chunks]
                cos_scores = [0.0] * len(all_chunks)

        bm25_raw = self.bm25.score_corpus(query, [c.get("content", "") for c in all_chunks])
        max_vec = max(cos_scores) if cos_scores else 0.0
        max_bm25 = max(bm25_raw) if bm25_raw else 0.0

        scored_items = []
        for i, chunk in enumerate(all_chunks):
            norm_vec = (cos_scores[i] / max_vec) if (use_hybrid and max_vec > 0) else 0.0
            norm_bm25 = (bm25_raw[i] / max_bm25) if max_bm25 > 0 else 0.0
            combined = ((self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)) if use_hybrid else norm_bm25
            scored_items.append({
                "chunk_id": chunk.get("chunk_id", f"{chunk.get('paper_id')}_c{i}"),
                "paper_id": chunk.get("paper_id"),
                "chunk_index": chunk.get("chunk_index", i),
                "content": chunk.get("content", ""),
                "page_number": chunk.get("page_number", 1),
                "section": chunk.get("section", "General"),
                "score": round(combined, 4),
                "vector_score": round(norm_vec, 4),
                "bm25_score": round(norm_bm25, 4),
                "retrieval_source": chunk.get("_retrieval_source", "sqlite"),
                "fetch_latency_ms": chunk.get("_fetch_latency_ms", 0.0),
            })

        selected = _apply_multi_paper_selection(scored_items, top_k=top_k, per_paper_cap=per_paper_cap)
        return RetrievalResult(selected, retrieval_mode=retrieval_mode, lexical_reason=lexical_reason)


def _apply_multi_paper_selection(
    scored_items: List[Dict[str, Any]],
    *,
    top_k: int = 8,
    per_paper_cap: int = 4,
) -> List[Dict[str, Any]]:
    scored_items.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))
    selected: List[Dict[str, Any]] = []
    counts_by_paper: Dict[str, int] = {}
    for item in scored_items:
        if len(selected) >= top_k:
            break
        if item["score"] <= 0:
            continue
        pid = item["paper_id"]
        if counts_by_paper.get(pid, 0) >= per_paper_cap:
            continue
        selected.append(item)
        counts_by_paper[pid] = counts_by_paper.get(pid, 0) + 1

    best_global_score = scored_items[0]["score"] if scored_items else 0.0
    if best_global_score > 0:
        floor_threshold = 0.5 * best_global_score
        best_by_paper: Dict[str, Dict[str, Any]] = {}
        for item in scored_items:
            pid = item["paper_id"]
            if pid not in best_by_paper:
                best_by_paper[pid] = item
        for pid, best_item in best_by_paper.items():
            if counts_by_paper.get(pid, 0) > 0:
                continue
            if best_item["score"] < floor_threshold:
                continue
            if len(selected) < top_k:
                selected.append(best_item)
                counts_by_paper[pid] = 1
            else:
                replace_idx = None
                for idx in range(len(selected) - 1, -1, -1):
                    if counts_by_paper.get(selected[idx]["paper_id"], 0) > 1:
                        replace_idx = idx
                        break
                if replace_idx is None:
                    replace_idx = len(selected) - 1
                removed_pid = selected[replace_idx]["paper_id"]
                counts_by_paper[removed_pid] -= 1
                selected[replace_idx] = best_item
                counts_by_paper[pid] = 1
        selected.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))
    return selected[:top_k]
