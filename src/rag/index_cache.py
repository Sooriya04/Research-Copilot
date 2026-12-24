"""
src/rag/index_cache.py
File use: Immutable in-process PaperIndex (L2-normalized float32 matrix + precomputed BM25 TF/df/lengths) with byte-budgeted LRU cache and single-flight builder.
- PaperIndex: Immutable per-paper vector matrix, eligibility mask, chunk metadata (no vectors), and precomputed BM25 statistics.
- PaperIndexCache: Byte-budgeted LRU (default settings.rag_index_cache_mb), refcount protection for in-flight queries, version-checked rebuilds, and stats counters.
- invalidate_index / get_index_cache: Shared hooks called by ingestion, re-embed, delete, and warm-up paths.
"""

import asyncio
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.vecstore import LEGACY_UNVERIFIED_MODEL, blob_to_vec

_TOKEN_RE = re.compile(r"\b[a-zA-Z0-9_\-\.]{2,}\b")


def tokenize_for_bm25(text: str) -> List[str]:
    """Shared tokenizer matching BM25Ranker.tokenize exactly."""
    return _TOKEN_RE.findall((text or "").lower())


def version_hash(version: Tuple[Any, ...]) -> str:
    raw = "|".join(str(x) for x in version)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class PaperIndex:
    """Immutable per-paper vector + BM25 index (never mutated after build)."""

    paper_id: str
    version: Tuple[Any, ...]
    version_hash: str
    chunks: Tuple[Dict[str, Any], ...]  # metadata/text only, NO vectors
    matrix: np.ndarray  # float32 (N, dim), L2-normalized rows (zero vectors stay zero)
    eligible: np.ndarray  # bool (N,)
    chunk_models: Tuple[Optional[str], ...]
    chunk_dims: Tuple[int, ...]
    dim: int
    model: Optional[str]
    eligible_ratio: float
    bm25_tfs: Tuple[Counter, ...]
    bm25_lens: Tuple[int, ...]
    bm25_df: Dict[str, int]
    bm25_total_len: int
    size_bytes: int
    source: str = "sqlite"  # "memory" | "redis" | "sqlite"
    build_ms: float = 0.0
    built_at: float = field(default_factory=time.time)


def _estimate_bm25_bytes(bm25_tfs: Tuple[Counter, ...], bm25_df: Dict[str, int]) -> int:
    tf_entries = sum(len(tf) for tf in bm25_tfs)
    return (tf_entries * 64) + (len(bm25_df) * 64) + 1024


def _build_index_sync(
    paper_id: str,
    version: Tuple[Any, ...],
    v_hash: str,
    chunk_metas: List[Dict[str, Any]],
    raw_blobs: List[Optional[bytes]],
    raw_jsons: List[Optional[Any]],
    raw_models: List[Optional[str]],
    raw_dims: List[Optional[int]],
    provider_model: Optional[str],
    pre_matrix: Optional[np.ndarray] = None,
    pre_eligible: Optional[np.ndarray] = None,
    source: str = "sqlite",
) -> PaperIndex:
    t0 = time.perf_counter()
    n = len(chunk_metas)

    # Determine dominant/target dimension
    dim = 0
    if pre_matrix is not None and pre_matrix.ndim == 2:
        dim = int(pre_matrix.shape[1])
    else:
        for d in raw_dims:
            if d and d > 0:
                dim = int(d)
                break
        if dim == 0:
            for j in raw_jsons:
                if isinstance(j, list) and j:
                    dim = len(j)
                    break

    if pre_matrix is not None and pre_eligible is not None:
        matrix = np.ascontiguousarray(pre_matrix, dtype=np.float32)
        eligible = np.ascontiguousarray(pre_eligible, dtype=bool)
        if matrix.shape[0] != n:
            matrix = np.zeros((n, 0), dtype=np.float32)
            eligible = np.zeros(n, dtype=bool)
            dim = 0
    else:
        matrix = np.zeros((n, dim), dtype=np.float32) if dim > 0 else np.zeros((n, 0), dtype=np.float32)
        eligible = np.zeros(n, dtype=bool)
        actual_dims: List[int] = [0] * n
        for i in range(n):
            blob = raw_blobs[i]
            j_vec = raw_jsons[i]
            c_model = raw_models[i]
            c_dim = raw_dims[i]
            arr: Optional[np.ndarray] = None
            if blob is not None and c_dim:
                try:
                    arr = blob_to_vec(blob, int(c_dim))
                except ValueError:
                    arr = None
            elif j_vec is not None:
                parsed = json.loads(j_vec) if isinstance(j_vec, str) else j_vec
                if isinstance(parsed, list) and parsed:
                    arr = np.asarray(parsed, dtype=np.float32)

            if arr is None or arr.size == 0:
                continue
            actual_dims[i] = int(arr.size)
            if (
                c_model is None
                or c_model == LEGACY_UNVERIFIED_MODEL
                or (provider_model and c_model != provider_model)
            ):
                continue
            if dim > 0 and arr.size != dim:
                continue
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                matrix[i] = arr / norm
            eligible[i] = True
        raw_dims = actual_dims

    # Precompute BM25 structures using the exact existing tokenizer
    tfs: List[Counter] = []
    lens: List[int] = []
    df: Dict[str, int] = {}
    total_len = 0
    for c in chunk_metas:
        tokens = tokenize_for_bm25(c.get("content", ""))
        tf = Counter(tokens)
        tfs.append(tf)
        ln = len(tokens)
        lens.append(ln)
        total_len += ln
        for term in tf.keys():
            df[term] = df.get(term, 0) + 1

    eligible_ratio = float(eligible.sum() / n) if n > 0 else 0.0
    tfs_tuple = tuple(tfs)
    size_bytes = int(matrix.nbytes + eligible.nbytes + _estimate_bm25_bytes(tfs_tuple, df))
    build_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    return PaperIndex(
        paper_id=paper_id,
        version=version,
        version_hash=v_hash,
        chunks=tuple(chunk_metas),
        matrix=matrix,
        eligible=eligible,
        chunk_models=tuple(raw_models),
        chunk_dims=tuple(int(d or 0) for d in raw_dims),
        dim=dim,
        model=provider_model,
        eligible_ratio=eligible_ratio,
        bm25_tfs=tfs_tuple,
        bm25_lens=tuple(lens),
        bm25_df=df,
        bm25_total_len=total_len,
        size_bytes=size_bytes,
        source=source,
        build_ms=build_ms,
    )


async def fetch_paper_version(db: AsyncSession, paper_id: str) -> Tuple[Any, ...]:
    """Cheap single-query version token: (chunk_count, max_chunk_id, embedding_model, embedding_state, updated_at)."""
    c_row = (
        await db.execute(
            select(func.count(PaperChunkModel.id), func.max(PaperChunkModel.id)).where(
                PaperChunkModel.paper_id == paper_id
            )
        )
    ).one()
    p_row = (
        await db.execute(
            select(
                PaperDocumentModel.embedding_model,
                PaperDocumentModel.embedding_state,
                PaperDocumentModel.embedding_updated_at,
            ).where(PaperDocumentModel.id == paper_id)
        )
    ).one_or_none()
    count = int(c_row[0] or 0)
    max_id = str(c_row[1] or "")
    if p_row is not None:
        return (count, max_id, p_row[0] or "", p_row[1] or "", str(p_row[2] or ""))
    return (count, max_id, "", "", "")


class PaperIndexCache:
    """Thread-safe, byte-budgeted LRU cache of immutable PaperIndex entries with single-flight build."""

    def __init__(self, max_bytes: Optional[int] = None) -> None:
        mb = int(getattr(settings, "rag_index_cache_mb", 256))
        self.max_bytes = max_bytes if max_bytes is not None else mb * 1024 * 1024
        self._entries: "OrderedDict[str, PaperIndex]" = OrderedDict()
        self._refcounts: Dict[str, int] = {}
        self._build_locks: Dict[str, asyncio.Lock] = {}
        self._total_bytes: int = 0
        self.hits: int = 0
        self.misses: int = 0
        self.evictions: int = 0

    def _get_lock(self, paper_id: str) -> asyncio.Lock:
        lock = self._build_locks.get(paper_id)
        if lock is None:
            lock = asyncio.Lock()
            self._build_locks[paper_id] = lock
        return lock

    def _evict_if_needed(self) -> None:
        if self._total_bytes <= self.max_bytes:
            return
        for pid in list(self._entries.keys()):
            if self._total_bytes <= self.max_bytes:
                break
            if self._refcounts.get(pid, 0) > 0:
                continue
            entry = self._entries.pop(pid, None)
            if entry is not None:
                self._total_bytes = max(0, self._total_bytes - entry.size_bytes)
                self.evictions += 1

    def put(self, idx: PaperIndex) -> None:
        old = self._entries.pop(idx.paper_id, None)
        if old is not None:
            self._total_bytes = max(0, self._total_bytes - old.size_bytes)
        self._entries[idx.paper_id] = idx
        self._entries.move_to_end(idx.paper_id)
        self._total_bytes += idx.size_bytes
        self._evict_if_needed()

    def get_if_valid(self, paper_id: str, version: Tuple[Any, ...]) -> Optional[PaperIndex]:
        entry = self._entries.get(paper_id)
        if entry is None:
            return None
        if entry.version != version:
            return None
        self._entries.move_to_end(paper_id)
        return entry

    def mark_evictable_first(self, paper_ids: List[str]) -> None:
        """Move previous workspace indexes to the LRU eviction front without dropping in-use ones."""
        for pid in paper_ids:
            if pid in self._entries:
                self._entries.move_to_end(pid, last=False)

    def invalidate(self, paper_id: str) -> None:
        entry = self._entries.pop(paper_id, None)
        if entry is not None:
            self._total_bytes = max(0, self._total_bytes - entry.size_bytes)

    def clear(self) -> None:
        self._entries.clear()
        self._refcounts.clear()
        self._total_bytes = 0

    def stats(self) -> Dict[str, Any]:
        return {
            "papers": len(self._entries),
            "bytes": self._total_bytes,
            "budget_bytes": self.max_bytes,
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
        }

    @asynccontextmanager
    async def acquire(
        self,
        paper_id: str,
        db: AsyncSession,
        *,
        provider_model: Optional[str] = None,
        active_cache: Optional[Any] = None,
        version: Optional[Tuple[Any, ...]] = None,
    ):
        """Yield an immutable PaperIndex pinned by refcount so LRU cannot evict it while in use."""
        idx = await self.get_or_build(
            paper_id,
            db,
            provider_model=provider_model,
            active_cache=active_cache,
            version=version,
            pin=True,
        )
        try:
            yield idx
        finally:
            rc = self._refcounts.get(paper_id, 1) - 1
            if rc <= 0:
                self._refcounts.pop(paper_id, None)
            else:
                self._refcounts[paper_id] = rc
            self._evict_if_needed()

    async def get_or_build(
        self,
        paper_id: str,
        db: AsyncSession,
        *,
        provider_model: Optional[str] = None,
        active_cache: Optional[Any] = None,
        version: Optional[Tuple[Any, ...]] = None,
        pin: bool = False,
    ) -> PaperIndex:
        ver = version if version is not None else await fetch_paper_version(db, paper_id)
        cached = self.get_if_valid(paper_id, ver)
        if cached is not None and cached.model == provider_model:
            self.hits += 1
            if pin:
                self._refcounts[paper_id] = self._refcounts.get(paper_id, 0) + 1
            return cached

        async with self._get_lock(paper_id):
            cached = self.get_if_valid(paper_id, ver)
            if cached is not None and cached.model == provider_model:
                self.hits += 1
                if pin:
                    self._refcounts[paper_id] = self._refcounts.get(paper_id, 0) + 1
                return cached

            if pin:
                self._refcounts[paper_id] = self._refcounts.get(paper_id, 0) + 1
            self.misses += 1
            v_hash = version_hash(ver)

            # 1. Try Redis binary cache first (matrix bytes + chunk text without vectors)
            if active_cache and hasattr(active_cache, "get_binary_embeddings"):
                try:
                    bin_hit = await active_cache.get_binary_embeddings(paper_id, v_hash)
                    text_chunks = await active_cache.get_chunks(paper_id) if bin_hit else None
                    if bin_hit and text_chunks and len(text_chunks) == len(bin_hit["meta"].get("chunk_ids", [])):
                        meta = bin_hit["meta"]
                        dim = int(meta.get("dim") or 0)
                        n = len(text_chunks)
                        mat = (
                            np.frombuffer(bin_hit["bytes"], dtype="<f4").reshape(n, dim).copy()
                            if dim > 0 and len(bin_hit["bytes"]) == n * dim * 4
                            else np.zeros((n, 0), dtype=np.float32)
                        )
                        elig = np.asarray(meta.get("eligible_mask") or [0] * n, dtype=bool)
                        if meta.get("model") == provider_model:
                            clean_metas = [
                                {
                                    "chunk_id": c.get("chunk_id") or c.get("id"),
                                    "paper_id": c.get("paper_id") or paper_id,
                                    "chunk_index": c.get("chunk_index", i),
                                    "content": c.get("content", ""),
                                    "page_number": c.get("page_number", 1),
                                    "section": c.get("section", "General"),
                                }
                                for i, c in enumerate(text_chunks)
                            ]
                            models = [meta.get("model") if elig[i] else None for i in range(n)]
                            dims = [dim if elig[i] else 0 for i in range(n)]
                            idx = await asyncio.to_thread(
                                _build_index_sync,
                                paper_id,
                                ver,
                                v_hash,
                                clean_metas,
                                [None] * n,
                                [None] * n,
                                models,
                                dims,
                                provider_model,
                                mat,
                                elig,
                                "redis",
                            )
                            self.put(idx)
                            return idx
                    elif not bin_hit and hasattr(active_cache, "get_chunks"):
                        text_chunks = await active_cache.get_chunks(paper_id)
                        if text_chunks and all(c.get("embedding_model") is None and not c.get("embedding_json") for c in text_chunks):
                            clean_metas = [
                                {
                                    "chunk_id": c.get("chunk_id") or c.get("id"),
                                    "paper_id": c.get("paper_id") or paper_id,
                                    "chunk_index": c.get("chunk_index", i),
                                    "content": c.get("content", ""),
                                    "page_number": c.get("page_number", 1),
                                    "section": c.get("section", "General"),
                                }
                                for i, c in enumerate(text_chunks)
                            ]
                            n = len(clean_metas)
                            idx = await asyncio.to_thread(
                                _build_index_sync,
                                paper_id,
                                ver,
                                v_hash,
                                clean_metas,
                                [None] * n,
                                [None] * n,
                                [None] * n,
                                [0] * n,
                                provider_model,
                                np.zeros((n, 0), dtype=np.float32),
                                np.zeros(n, dtype=bool),
                                "redis",
                            )
                            self.put(idx)
                            return idx
                except Exception as exc:
                    logger.debug("[PaperIndexCache] Redis binary load note for '%s': %s", paper_id, exc)

            # 2. Load strictly needed columns from SQLite (NO unneeded JSON blobs)
            stmt = (
                select(
                    PaperChunkModel.id,
                    PaperChunkModel.paper_id,
                    PaperChunkModel.chunk_index,
                    PaperChunkModel.content,
                    PaperChunkModel.page_number,
                    PaperChunkModel.section,
                    PaperChunkModel.embedding_model,
                    PaperChunkModel.embedding_dim,
                    PaperChunkModel.embedding_blob,
                )
                .where(PaperChunkModel.paper_id == paper_id)
                .order_by(PaperChunkModel.chunk_index)
            )
            rows = (await db.execute(stmt)).all()

            # Only fetch embedding_json for rows missing embedding_blob (legacy fallback)
            missing_blob_ids = [r[0] for r in rows if r[8] is None]
            json_by_id: Dict[str, Any] = {}
            if missing_blob_ids:
                j_rows = (
                    await db.execute(
                        select(PaperChunkModel.id, PaperChunkModel.embedding_json).where(
                            PaperChunkModel.id.in_(missing_blob_ids)
                        )
                    )
                ).all()
                json_by_id = {jr[0]: jr[1] for jr in j_rows}

            chunk_metas: List[Dict[str, Any]] = []
            raw_blobs: List[Optional[bytes]] = []
            raw_jsons: List[Optional[Any]] = []
            raw_models: List[Optional[str]] = []
            raw_dims: List[Optional[int]] = []
            for cid, pid, cidx, content, pnum, sec, emod, edim, eblob in rows:
                chunk_metas.append({
                    "chunk_id": cid,
                    "paper_id": pid,
                    "chunk_index": cidx,
                    "content": content or "",
                    "page_number": pnum or 1,
                    "section": sec or "General",
                })
                raw_blobs.append(eblob)
                raw_jsons.append(json_by_id.get(cid))
                raw_models.append(emod)
                raw_dims.append(edim)

            idx = await asyncio.to_thread(
                _build_index_sync,
                paper_id,
                ver,
                v_hash,
                chunk_metas,
                raw_blobs,
                raw_jsons,
                raw_models,
                raw_dims,
                provider_model,
                None,
                None,
                "sqlite",
            )
            self.put(idx)

            # Populate Redis binary cache (best-effort)
            if active_cache and hasattr(active_cache, "set_binary_embeddings"):
                try:
                    await active_cache.set_binary_embeddings(
                        paper_id=paper_id,
                        version_hash=v_hash,
                        matrix=idx.matrix,
                        chunk_ids=[c["chunk_id"] for c in idx.chunks],
                        dim=idx.dim,
                        model=idx.model,
                        eligible_mask=idx.eligible.astype(np.uint8).tolist(),
                        version=list(ver),
                    )
                except Exception as exc:
                    logger.debug("[PaperIndexCache] Redis binary write note for '%s': %s", paper_id, exc)

            return idx


_index_cache_singleton: Optional[PaperIndexCache] = None


def get_index_cache() -> PaperIndexCache:
    global _index_cache_singleton
    if _index_cache_singleton is None:
        _index_cache_singleton = PaperIndexCache()
    return _index_cache_singleton


def invalidate_index(paper_id: str) -> None:
    """Explicit invalidation hook called alongside active_cache.invalidate_paper."""
    if _index_cache_singleton is not None:
        _index_cache_singleton.invalidate(paper_id)
