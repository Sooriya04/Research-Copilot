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
import zlib

import numpy as np
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperBM25Model, PaperChunkModel, PaperDocumentModel, utcnow
from src.rag.vecstore import LEGACY_UNVERIFIED_MODEL, blob_to_vec

TOKENIZER_VERSION = "v1"
_TOKEN_RE = re.compile(r"\b[a-zA-Z0-9_\-\.]{2,}\b")


def serialize_bm25_blob(
    tfs: Tuple[Counter, ...],
    lens: Tuple[int, ...],
    df: Dict[str, int],
    total_len: int,
    tokenizer_version: str = TOKENIZER_VERSION,
) -> bytes:
    """Safely serialize precomputed BM25 structures as zlib-compressed JSON (never pickle)."""
    payload = {
        "tv": tokenizer_version,
        "tfs": [dict(c) for c in tfs],
        "lens": list(lens),
        "df": df,
        "total": int(total_len),
    }
    return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), level=1)


def deserialize_bm25_blob(blob: bytes, expected_tokenizer_version: str = TOKENIZER_VERSION) -> Optional[Tuple[Tuple[Counter, ...], Tuple[int, ...], Dict[str, int], int]]:
    """Deserialize zlib-compressed JSON BM25 blob. Returns None on corrupt/mismatch."""
    if not blob:
        return None
    try:
        data = json.loads(zlib.decompress(blob).decode("utf-8"))
        if not isinstance(data, dict) or data.get("tv") != expected_tokenizer_version:
            return None
        tfs = tuple(Counter(tf) for tf in data["tfs"])
        lens = tuple(int(x) for x in data["lens"])
        df = {str(k): int(v) for k, v in data["df"].items()}
        total_len = int(data["total"])
        return tfs, lens, df, total_len
    except Exception:
        return None


async def delete_paper_bm25(db: AsyncSession, paper_id: str) -> None:
    try:
        await db.execute(delete(PaperBM25Model).where(PaperBM25Model.paper_id == paper_id))
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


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
    timings: Dict[str, float] = field(default_factory=dict)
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
    pre_bm25: Optional[Tuple[Tuple[Counter, ...], Tuple[int, ...], Dict[str, int], int]] = None,
    pre_normalized: bool = True,
    source: str = "sqlite",
    extra_timings: Optional[Dict[str, float]] = None,
) -> PaperIndex:
    t0 = time.perf_counter()
    n = len(chunk_metas)
    blob_to_numpy_ms = 0.0
    normalize_ms = 0.0
    tokenize_bm25_build_ms = 0.0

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
        t_np = time.perf_counter()
        if pre_matrix.dtype == np.float32 and pre_matrix.flags["C_CONTIGUOUS"]:
            matrix = pre_matrix
        else:
            matrix = np.ascontiguousarray(pre_matrix, dtype=np.float32)
        eligible = np.ascontiguousarray(pre_eligible, dtype=bool)
        if matrix.shape[0] != n:
            matrix = np.zeros((n, 0), dtype=np.float32)
            eligible = np.zeros(n, dtype=bool)
            dim = 0
        blob_to_numpy_ms = round((time.perf_counter() - t_np) * 1000.0, 3)
        if not pre_normalized and dim > 0 and n > 0:
            t_n0 = time.perf_counter()
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            norms = np.where(norms > 0.0, norms, 1.0)
            matrix = (matrix / norms).astype(np.float32, copy=False)
            normalize_ms = round((time.perf_counter() - t_n0) * 1000.0, 3)
    else:
        matrix = np.zeros((n, dim), dtype=np.float32) if dim > 0 else np.zeros((n, 0), dtype=np.float32)
        eligible = np.zeros(n, dtype=bool)
        actual_dims: List[int] = [0] * n
        t_np = time.perf_counter()
        norm_acc = 0.0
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
            t_n0 = time.perf_counter()
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                matrix[i] = arr / norm
            norm_acc += (time.perf_counter() - t_n0)
            eligible[i] = True
        normalize_ms = round(norm_acc * 1000.0, 3)
        blob_to_numpy_ms = round(max(0.0, (time.perf_counter() - t_np - norm_acc)) * 1000.0, 3)
        raw_dims = actual_dims

    # Reuse persisted BM25 structures when available (skips tokenization completely)
    if pre_bm25 is not None and len(pre_bm25[0]) == n:
        tfs_tuple, lens_tuple, df, total_len = pre_bm25
        tokenize_bm25_build_ms = 0.0
    else:
        t_bm = time.perf_counter()
        tfs: List[Counter] = []
        lens: List[int] = []
        df = {}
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
        tfs_tuple = tuple(tfs)
        lens_tuple = tuple(lens)
        tokenize_bm25_build_ms = round((time.perf_counter() - t_bm) * 1000.0, 3)

    eligible_ratio = float(eligible.sum() / n) if n > 0 else 0.0
    size_bytes = int(matrix.nbytes + eligible.nbytes + _estimate_bm25_bytes(tfs_tuple, df))
    build_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    timings_dict = {
        "blob_to_numpy_ms": blob_to_numpy_ms,
        "normalize_ms": normalize_ms,
        "tokenize_bm25_build_ms": tokenize_bm25_build_ms,
    }
    if extra_timings:
        timings_dict.update(extra_timings)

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
        bm25_lens=lens_tuple,
        bm25_df=df,
        bm25_total_len=total_len,
        size_bytes=size_bytes,
        source=source,
        build_ms=build_ms,
        timings=timings_dict,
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

            # 1. Try single pipelined Redis bundle first (binary matrix + meta + BM25 blob + text chunks)
            redis_bm25_blob: Optional[bytes] = None
            if active_cache and hasattr(active_cache, "get_paper_bundle"):
                try:
                    t_rb = time.perf_counter()
                    bundle = await active_cache.get_paper_bundle(paper_id, v_hash)
                    rb_ms = round((time.perf_counter() - t_rb) * 1000.0, 3)
                    if bundle:
                        redis_bm25_blob = bundle.get("bm25_blob")
                        text_chunks = bundle.get("chunks")
                        raw_bytes = bundle.get("bytes")
                        meta = bundle.get("meta")
                        if raw_bytes is not None and meta and text_chunks and len(text_chunks) == len(meta.get("chunk_ids", [])):
                            dim = int(meta.get("dim") or 0)
                            n = len(text_chunks)
                            mat = (
                                np.frombuffer(raw_bytes, dtype="<f4").reshape(n, dim)
                                if dim > 0 and len(raw_bytes) == n * dim * 4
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
                                pre_bm25 = deserialize_bm25_blob(redis_bm25_blob) if redis_bm25_blob else None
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
                                    pre_bm25,
                                    bool(meta.get("normalized", True)),
                                    "redis",
                                    {"redis_binary_ms": rb_ms},
                                )
                                self.put(idx)
                                # If Redis had vectors+chunks but missed BM25 blob, persist it back
                                if pre_bm25 is None and len(idx.chunks) > 0:
                                    bm25_b = serialize_bm25_blob(idx.bm25_tfs, idx.bm25_lens, idx.bm25_df, idx.bm25_total_len)
                                    await active_cache.set_binary_embeddings(
                                        paper_id=paper_id,
                                        version_hash=v_hash,
                                        matrix=idx.matrix,
                                        chunk_ids=[c["chunk_id"] for c in idx.chunks],
                                        dim=idx.dim,
                                        model=idx.model,
                                        eligible_mask=idx.eligible.astype(np.uint8).tolist(),
                                        version=list(ver),
                                        bm25_blob=bm25_b,
                                        normalized=True,
                                    )
                                return idx
                        elif text_chunks and raw_bytes is None and all(
                            c.get("embedding_model") is None and not c.get("embedding_json") for c in text_chunks
                        ):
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
                            pre_bm25 = deserialize_bm25_blob(redis_bm25_blob) if redis_bm25_blob else None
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
                                pre_bm25,
                                True,
                                "redis",
                                {"redis_text_ms": rb_ms},
                            )
                            self.put(idx)
                            return idx
                except Exception as exc:
                    logger.debug("[PaperIndexCache] Redis bundle load note for '%s': %s", paper_id, exc)

            # 2. Load strictly needed columns from SQLite (NO unneeded JSON blobs) + persisted paper_bm25
            t_db = time.perf_counter()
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

            pre_bm25 = None
            try:
                bm_row = (
                    await db.execute(
                        select(PaperBM25Model.version_hash, PaperBM25Model.tokenizer_version, PaperBM25Model.blob)
                        .where(PaperBM25Model.paper_id == paper_id)
                    )
                ).one_or_none()
                if bm_row and bm_row[0] == v_hash and bm_row[1] == TOKENIZER_VERSION:
                    pre_bm25 = deserialize_bm25_blob(bm_row[2])
            except Exception:
                pre_bm25 = None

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
            db_load_ms = round((time.perf_counter() - t_db) * 1000.0, 3)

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
                pre_bm25,
                True,
                "sqlite",
                {"db_load_ms": db_load_ms},
            )
            self.put(idx)

            # Persist BM25 blob (safe zlib-compressed JSON) to SQLite and Redis
            bm25_blob: Optional[bytes] = None
            if len(idx.chunks) > 0 and pre_bm25 is None:
                bm25_blob = await asyncio.to_thread(
                    serialize_bm25_blob,
                    idx.bm25_tfs,
                    idx.bm25_lens,
                    idx.bm25_df,
                    idx.bm25_total_len,
                )
                try:
                    existing_bm = await db.get(PaperBM25Model, paper_id)
                    if existing_bm is not None:
                        existing_bm.version_hash = v_hash
                        existing_bm.tokenizer_version = TOKENIZER_VERSION
                        existing_bm.blob = bm25_blob
                        existing_bm.built_at = utcnow()
                    else:
                        db.add(
                            PaperBM25Model(
                                paper_id=paper_id,
                                version_hash=v_hash,
                                tokenizer_version=TOKENIZER_VERSION,
                                blob=bm25_blob,
                            )
                        )
                    await db.commit()
                except Exception as exc:
                    try:
                        await db.rollback()
                    except Exception:
                        pass
                    logger.debug("[PaperIndexCache] SQLite BM25 persist note for '%s': %s", paper_id, exc)

            # Populate Redis binary + BM25 cache (best-effort)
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
                        bm25_blob=bm25_blob,
                        normalized=True,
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
