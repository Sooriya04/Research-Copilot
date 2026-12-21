"""
src/rag/retriever.py
File use: Hybrid semantic + BM25 retriever for single-paper and multi-paper RAG over SQLite/Redis paper chunks.
- BM25Ranker: In-memory BM25 keyword scorer with Lucene-style IDF.
- cosine_similarity: Computes cosine similarity between embedding vectors.
- HybridRetriever.retrieve: Retrieves top-k chunks for a single paper using 0.6*vector + 0.4*bm25.
- HybridRetriever.retrieve_multi: Builds one shared BM25 index across selected papers, enforces 20k-chunk pre-filter, global top_k=8, per-paper cap=4, and 50%-score per-paper floor.
"""

import math
import re
import time
from typing import Any, Dict, List, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperChunkModel
from src.rag.embeddings import BaseEmbeddingProvider, get_embedding_provider


class BM25Ranker:
    """Lightweight in-memory BM25 ranker for chunk keyword relevance."""

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b

    def tokenize(self, text: str) -> List[str]:
        return re.findall(r"\b[a-zA-Z0-9_\-\.]{2,}\b", text.lower())

    def score_corpus(self, query: str, documents: List[str]) -> List[float]:
        q_tokens = self.tokenize(query)
        if not q_tokens or not documents:
            return [0.0] * len(documents)

        doc_tokens = [self.tokenize(d) for d in documents]
        N = len(documents)
        doc_lens = [len(dt) for dt in doc_tokens]
        avgdl = sum(doc_lens) / max(1, N)

        # Document frequencies for query terms
        df = {}
        for qt in set(q_tokens):
            df[qt] = sum(1 for dt in doc_tokens if qt in dt)

        scores = []
        for i, dt in enumerate(doc_tokens):
            score = 0.0
            dl = doc_lens[i]
            tf_map = {}
            for t in dt:
                tf_map[t] = tf_map.get(t, 0) + 1

            for qt in q_tokens:
                if qt not in tf_map:
                    continue
                tf = tf_map[qt]
                doc_freq = df.get(qt, 0)
                # Lucene-style IDF
                idf = math.log(1 + (N - doc_freq + 0.5) / (doc_freq + 0.5))
                denom = tf + self.k1 * (1 - self.b + self.b * (dl / max(1.0, avgdl)))
                score += idf * (tf * (self.k1 + 1)) / max(0.001, denom)
            scores.append(score)

        return scores


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Calculate cosine similarity between two float vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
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


class HybridRetriever:
    """Hybrid vector + BM25 retriever for paper chunks with Redis active-cache support."""

    def __init__(
        self,
        embedding_provider: Optional[BaseEmbeddingProvider] = None,
        active_cache: Optional[Any] = None,
        vector_weight: float = 0.6,
        bm25_weight: float = 0.4,
    ):
        self.embedding_provider = embedding_provider or get_embedding_provider()
        if active_cache is not None:
            self.active_cache = active_cache
        else:
            from src.rag.active_cache import get_active_paper_cache
            self.active_cache = get_active_paper_cache()
        self.vector_weight = vector_weight
        self.bm25_weight = bm25_weight
        self.bm25 = BM25Ranker()

    async def retrieve(
        self,
        paper_id: str,
        query: str,
        db: AsyncSession,
        top_k: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve most relevant chunks for a paper using combined vector & keyword search.
        
        Prioritizes Redis active-paper chunks cache to eliminate SQLite I/O overhead.
        """
        import time
        limit = top_k or getattr(settings, "rag_top_k", 5)

        # 1. Check Redis Active Paper Cache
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

        # Fall back to SQLite if not in Redis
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
                    "metadata": c.metadata_json or {},
                }
                for c in db_chunks
            ]

        fetch_latency = round((time.perf_counter() - t_fetch) * 1000, 2)

        if not chunks_list:
            logger.info("[HybridRetriever] No chunks found for paper_id='%s'", paper_id)
            return []

        # 2. Vector search (Semantic)
        t_vec = time.perf_counter()
        query_vec = await self.embedding_provider.embed_text(query)
        vector_scores: List[float] = []
        for c in chunks_list:
            chunk_vec = c.get("embedding_json")
            if chunk_vec and isinstance(chunk_vec, list):
                sim = cosine_similarity(query_vec, chunk_vec)
                vector_scores.append(max(0.0, sim))
            else:
                vector_scores.append(0.0)

        # 3. BM25 search (Keyword)
        chunk_texts = [c.get("content", "") for c in chunks_list]
        bm25_raw_scores = self.bm25.score_corpus(query, chunk_texts)

        # Normalize scores to [0, 1]
        max_vec = max(vector_scores) if vector_scores else 1.0
        max_bm25 = max(bm25_raw_scores) if bm25_raw_scores else 1.0

        scored_items = []
        for i, chunk in enumerate(chunks_list):
            norm_vec = (vector_scores[i] / max_vec) if max_vec > 0 else 0.0
            norm_bm25 = (bm25_raw_scores[i] / max_bm25) if max_bm25 > 0 else 0.0

            # Combined hybrid score
            hybrid = (self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)

            scored_items.append({
                "chunk_id": chunk.get("chunk_id", f"{paper_id}_c{i}"),
                "paper_id": chunk.get("paper_id", paper_id),
                "chunk_index": chunk.get("chunk_index", i),
                "content": chunk.get("content", ""),
                "page_number": chunk.get("page_number", 1),
                "section": chunk.get("section", "General"),
                "score": round(hybrid, 4),
                "vector_score": round(norm_vec, 4),
                "bm25_score": round(norm_bm25, 4),
                "retrieval_source": retrieval_source,
                "fetch_latency_ms": fetch_latency,
            })

        # Sort descending by hybrid score
        scored_items.sort(key=lambda x: x["score"], reverse=True)
        return scored_items[:limit]

    async def _load_chunks_for_paper(
        self, paper_id: str, db: AsyncSession
    ) -> tuple[List[Dict[str, Any]], str, float]:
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
                    "metadata": c.metadata_json or {},
                }
                for c in db_chunks
            ]

        fetch_latency = round((time.perf_counter() - t_fetch) * 1000, 2)
        return chunks_list, retrieval_source, fetch_latency

    async def retrieve_multi(
        self,
        paper_ids: List[str],
        query: str,
        db: AsyncSession,
        top_k: int = 8,
        per_paper_cap: int = 4,
        max_chunks: int = 20000,
    ) -> List[Dict[str, Any]]:
        """Retrieve and fairly merge chunks across multiple papers using a shared BM25 IDF index."""
        t_start = time.perf_counter()
        all_chunks: List[Dict[str, Any]] = []
        for pid in paper_ids:
            p_chunks, src, lat = await self._load_chunks_for_paper(pid, db)
            for c in p_chunks:
                item = dict(c)
                item["paper_id"] = item.get("paper_id") or pid
                item["_retrieval_source"] = src
                item["_fetch_latency_ms"] = lat
                all_chunks.append(item)

        if not all_chunks:
            return []

        query_vec = await self.embedding_provider.embed_text(query)
        cos_scores: List[float] = []
        for c in all_chunks:
            chunk_vec = c.get("embedding_json")
            if chunk_vec and isinstance(chunk_vec, list):
                cos_scores.append(max(0.0, cosine_similarity(query_vec, chunk_vec)))
            else:
                cos_scores.append(0.0)

        # Performance guard: if union exceeds max_chunks, restrict to top max_chunks by cosine before BM25
        if len(all_chunks) > max_chunks:
            logger.warning(
                "[HybridRetriever] Multi-paper chunk count (%d) exceeds %d; pre-filtering by cosine similarity",
                len(all_chunks),
                max_chunks,
            )
            paired = sorted(
                zip(all_chunks, cos_scores),
                key=lambda x: (-x[1], str(x[0].get("chunk_id", ""))),
            )[:max_chunks]
            all_chunks = [p[0] for p in paired]
            cos_scores = [p[1] for p in paired]

        bm25_raw = self.bm25.score_corpus(query, [c.get("content", "") for c in all_chunks])
        max_vec = max(cos_scores) if cos_scores else 0.0
        max_bm25 = max(bm25_raw) if bm25_raw else 0.0

        scored_items: List[Dict[str, Any]] = []
        for i, chunk in enumerate(all_chunks):
            norm_vec = (cos_scores[i] / max_vec) if max_vec > 0 else 0.0
            norm_bm25 = (bm25_raw[i] / max_bm25) if max_bm25 > 0 else 0.0
            hybrid = (self.vector_weight * norm_vec) + (self.bm25_weight * norm_bm25)
            scored_items.append({
                "chunk_id": chunk.get("chunk_id", f"{chunk.get('paper_id')}_c{i}"),
                "paper_id": chunk.get("paper_id"),
                "chunk_index": chunk.get("chunk_index", i),
                "content": chunk.get("content", ""),
                "page_number": chunk.get("page_number", 1),
                "section": chunk.get("section", "General"),
                "score": round(hybrid, 4),
                "vector_score": round(norm_vec, 4),
                "bm25_score": round(norm_bm25, 4),
                "retrieval_source": chunk.get("_retrieval_source", "sqlite"),
                "fetch_latency_ms": chunk.get("_fetch_latency_ms", 0.0),
            })

        # Deterministic sort independent of input paper_ids order
        scored_items.sort(key=lambda x: (-x["score"], str(x["chunk_id"])))

        # Initial greedy selection with per_paper_cap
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

        # Per-paper floor: guarantee at least 1 chunk for any paper with best score >= 50% of global best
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
                    # Replace lowest-scoring pick from a paper with >1 chunk, or lowest pick overall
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

        elapsed_ms = round((time.perf_counter() - t_start) * 1000, 2)
        logger.info(
            "[HybridRetriever] Multi-paper retrieval scored %d chunks across %d papers in %sms (selected=%d)",
            len(all_chunks),
            len(paper_ids),
            elapsed_ms,
            len(selected),
        )
        return selected[:top_k]
