import json
import re
import time
from typing import Any, Dict, List, Optional
try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperChunkModel, PaperDocumentModel


class ActivePaperCache:
    """Redis-backed active paper context and CAG cache layer.
    
    Provides high-speed in-memory retrieval of active paper context while SQLite
    remains the permanent source of truth. Gracefully falls back to SQLite if Redis
    is disabled or unavailable.
    """

    def __init__(
        self,
        redis_client: Optional[Any] = None,
        binary_redis_client: Optional[Any] = None,
        ttl_seconds: Optional[int] = None,
        enabled: Optional[bool] = None,
        redis_manager: Optional[Any] = None,
    ):
        self.enabled = getattr(settings, "redis_enabled", True) if enabled is None else enabled
        self.ttl = ttl_seconds or getattr(settings, "redis_active_paper_ttl", 3600)
        self._custom_client = redis_client
        self._custom_binary_client = binary_redis_client
        if redis_manager is not None:
            self._redis_manager = redis_manager
        else:
            from src.rag.redis_client import RecoveringRedisClient
            self._redis_manager = RecoveringRedisClient(
                enabled=self.enabled,
                text_client=redis_client,
                binary_client=binary_redis_client,
            )

    @property
    def _client(self) -> Optional[Any]:
        return self._redis_manager._text

    @property
    def _connection_failed(self) -> bool:
        return self._redis_manager._state == "open"

    @_connection_failed.setter
    def _connection_failed(self, val: bool) -> None:
        if val:
            self._redis_manager.record_failure("marked failed")
        else:
            self._redis_manager.record_success()

    async def get_client(self) -> Optional[Any]:
        """Obtain or lazily establish recovering Redis async text client."""
        if not self.enabled:
            return None
        if self._custom_client is not None:
            return self._custom_client
        return await self._redis_manager.get_text_client()

    async def get_binary_client(self) -> Optional[Any]:
        """Obtain or lazily establish recovering Redis async binary client (decode_responses=False)."""
        if not self.enabled:
            return None
        if self._custom_binary_client is not None:
            return self._custom_binary_client
        return await self._redis_manager.get_binary_client()

    def _emb_key(self, paper_id: str, v_hash: str) -> str:
        return f"paper:{paper_id}:emb:{v_hash}"

    def _emb_meta_key(self, paper_id: str, v_hash: str) -> str:
        return f"paper:{paper_id}:emb:meta:{v_hash}"

    def _bm25_key(self, paper_id: str, v_hash: str) -> str:
        return f"paper:{paper_id}:bm25:{v_hash}"

    async def get_paper_bundle(self, paper_id: str, v_hash: str) -> Optional[Dict[str, Any]]:
        """Single pipelined Redis read fetching binary matrix + meta + BM25 blob + text chunks in one round trip."""
        if self._custom_client is not None and self._custom_binary_client is None:
            chunks = await self.get_chunks(paper_id)
            if chunks is None:
                return None
            return {"bytes": None, "meta": None, "bm25_blob": None, "chunks": chunks}
        bin_cli = await self.get_binary_client()
        if not bin_cli:
            return None
        try:
            emb_k = self._emb_key(paper_id, v_hash)
            meta_k = self._emb_meta_key(paper_id, v_hash)
            bm25_k = self._bm25_key(paper_id, v_hash)
            chunks_k = self._chunks_key(paper_id)
            if hasattr(bin_cli, "mget"):
                raw_bytes, raw_meta, raw_bm25, raw_chunks = await bin_cli.mget(emb_k, meta_k, bm25_k, chunks_k)
            elif hasattr(bin_cli, "pipeline"):
                pipe = bin_cli.pipeline()
                pipe.get(emb_k)
                pipe.get(meta_k)
                pipe.get(bm25_k)
                pipe.get(chunks_k)
                raw_bytes, raw_meta, raw_bm25, raw_chunks = await pipe.execute()
            else:
                raw_bytes = await bin_cli.get(emb_k)
                raw_meta = await bin_cli.get(meta_k)
                raw_bm25 = await bin_cli.get(bm25_k)
                raw_chunks = await bin_cli.get(chunks_k)

            meta = None
            if raw_meta is not None:
                meta = json.loads(raw_meta.decode("utf-8") if isinstance(raw_meta, (bytes, bytearray)) else raw_meta)
            chunks = None
            if raw_chunks is not None:
                chunks = json.loads(raw_chunks.decode("utf-8") if isinstance(raw_chunks, (bytes, bytearray)) else raw_chunks)
            return {
                "bytes": bytes(raw_bytes) if raw_bytes is not None else None,
                "meta": meta,
                "bm25_blob": bytes(raw_bm25) if raw_bm25 is not None else None,
                "chunks": chunks,
            }
        except Exception as e:
            self._redis_manager.record_failure(e)
            return None

    async def get_binary_embeddings(self, paper_id: str, v_hash: str) -> Optional[Dict[str, Any]]:
        """Fetch binary float32 matrix bytes + JSON meta for a specific version hash."""
        bin_cli = await self.get_binary_client()
        if not bin_cli:
            return None
        try:
            raw_bytes = await bin_cli.get(self._emb_key(paper_id, v_hash))
            raw_meta = await bin_cli.get(self._emb_meta_key(paper_id, v_hash))
            if raw_bytes is None or raw_meta is None:
                return None
            meta = json.loads(raw_meta.decode("utf-8") if isinstance(raw_meta, (bytes, bytearray)) else raw_meta)
            return {"bytes": bytes(raw_bytes), "meta": meta}
        except Exception as e:
            self._redis_manager.record_failure(e)
            return None

    async def set_binary_embeddings(
        self,
        paper_id: str,
        version_hash: str,
        matrix: Any,
        chunk_ids: List[str],
        dim: int,
        model: Optional[str],
        eligible_mask: List[int],
        version: List[Any],
        bm25_blob: Optional[bytes] = None,
        normalized: bool = True,
    ) -> bool:
        """Store normalized float32 matrix bytes, metadata, and optional BM25 blob under versioned Redis keys."""
        bin_cli = await self.get_binary_client()
        if not bin_cli:
            return False
        try:
            raw_bytes = matrix.astype("<f4", copy=False).tobytes() if matrix is not None and matrix.size > 0 else b""
            meta_bytes = json.dumps({
                "chunk_ids": chunk_ids,
                "dim": dim,
                "model": model,
                "eligible_mask": eligible_mask,
                "version": version,
                "normalized": bool(normalized),
            }).encode("utf-8")
            if hasattr(bin_cli, "pipeline"):
                pipe = bin_cli.pipeline()
                pipe.set(self._emb_key(paper_id, version_hash), raw_bytes, ex=self.ttl)
                pipe.set(self._emb_meta_key(paper_id, version_hash), meta_bytes, ex=self.ttl)
                if bm25_blob is not None:
                    pipe.set(self._bm25_key(paper_id, version_hash), bm25_blob, ex=self.ttl)
                await pipe.execute()
            else:
                await bin_cli.set(self._emb_key(paper_id, version_hash), raw_bytes, ex=self.ttl)
                await bin_cli.set(self._emb_meta_key(paper_id, version_hash), meta_bytes, ex=self.ttl)
                if bm25_blob is not None:
                    await bin_cli.set(self._bm25_key(paper_id, version_hash), bm25_blob, ex=self.ttl)
            return True
        except Exception as e:
            self._redis_manager.record_failure(e)
            return False

    def _meta_key(self, paper_id: str) -> str:
        return f"paper:{paper_id}:metadata"

    def _chunks_key(self, paper_id: str) -> str:
        return f"paper:{paper_id}:chunks"

    def _context_key(self, paper_id: str) -> str:
        return f"paper:{paper_id}:context"

    def _evidence_key(self, paper_id: str) -> str:
        return f"paper:{paper_id}:evidence"

    def _reproduction_map_key(self, paper_id: str) -> str:
        return f"paper:{paper_id}:reproduction_map"

    def _html_cache_key(self, paper_id: str) -> str:
        match = re.search(r"(\d{4}\.\d{4,5})(?:v\d+)?|([a-z\-]+(?:\.[a-z]{2})?/\d{7})", paper_id)
        if match:
            aid = match.group(1) or match.group(2)
            clean_id = f"arxiv_{aid}"
        else:
            clean_id = re.sub(r"[^a-zA-Z0-9._-]", "_", paper_id.strip())
        return f"paper:{clean_id}:html_pages"

    def _active_key(self) -> str:
        return "active_paper:current"

    async def is_available(self) -> bool:
        """Check if Redis cache backend is online and responding."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.ping()
            return True
        except Exception:
            return False

    async def is_cached(self, paper_id: str) -> bool:
        """Check whether paper metadata exists in Redis."""
        client = await self.get_client()
        if not client:
            return False
        try:
            return bool(await client.exists(self._meta_key(paper_id)))
        except Exception as e:
            logger.warning("[ActivePaperCache] is_cached check failed for '%s': %s", paper_id, e)
            return False

    async def get_paper(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve cached paper metadata from Redis."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._meta_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting paper '%s': %s", paper_id, e)
        return None

    async def get_chunks(self, paper_id: str) -> Optional[List[Dict[str, Any]]]:
        """Retrieve cached chunk list from Redis for zero-DB hybrid retrieval."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._chunks_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting chunks for '%s': %s", paper_id, e)
        return None

    async def get_context(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve CAG overview context from Redis."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._context_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting context for '%s': %s", paper_id, e)
        return None

    async def get_evidence(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve grounded evidence package from Redis cache."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._evidence_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting evidence for '%s': %s", paper_id, e)
        return None

    async def set_evidence(
        self, paper_id: str, evidence_data: Dict[str, Any], ttl: Optional[int] = None
    ) -> bool:
        """Store grounded evidence package into Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            ex_ttl = ttl or self.ttl
            await client.set(self._evidence_key(paper_id), json.dumps(evidence_data), ex=ex_ttl)
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error caching evidence for '%s': %s", paper_id, e)
            return False

    async def invalidate_evidence(self, paper_id: str) -> bool:
        """Evict evidence package from Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.delete(self._evidence_key(paper_id))
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error invalidating evidence for '%s': %s", paper_id, e)
            return False

    async def get_reproduction_map(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve cached reproduction map from Redis."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._reproduction_map_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting reproduction map for '%s': %s", paper_id, e)
        return None

    async def set_reproduction_map(
        self, paper_id: str, map_data: Dict[str, Any], ttl: Optional[int] = None
    ) -> bool:
        """Store reproduction map into Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            ex_ttl = ttl or self.ttl
            await client.set(self._reproduction_map_key(paper_id), json.dumps(map_data), ex=ex_ttl)
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error caching reproduction map for '%s': %s", paper_id, e)
            return False

    async def invalidate_reproduction_map(self, paper_id: str) -> bool:
        """Evict reproduction map from Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.delete(self._reproduction_map_key(paper_id))
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error invalidating reproduction map for '%s': %s", paper_id, e)
            return False

    async def get_html_pages(self, paper_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve cached converted HTML page bundle from Redis."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(self._html_cache_key(paper_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("[ActivePaperCache] Error getting html pages for '%s': %s", paper_id, e)
        return None

    async def set_html_pages(
        self, paper_id: str, pages_data: Dict[str, Any], ttl: Optional[int] = None
    ) -> bool:
        """Store converted HTML page bundle into Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            ex_ttl = ttl or getattr(settings, "redis_html_cache_ttl", 604800)
            await client.set(self._html_cache_key(paper_id), json.dumps(pages_data), ex=ex_ttl)
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error caching html pages for '%s': %s", paper_id, e)
            return False

    async def invalidate_html_pages(self, paper_id: str) -> bool:
        """Evict converted HTML page bundle from Redis cache."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.delete(self._html_cache_key(paper_id))
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error deleting html pages for '%s': %s", paper_id, e)
            return False

    async def get_json(self, key: str) -> Optional[Any]:
        """Retrieve arbitrary JSON value from Redis."""
        client = await self.get_client()
        if not client:
            return None
        try:
            raw = await client.get(key)
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.debug("[ActivePaperCache] Error reading key '%s': %s", key, e)
        return None

    async def set_json(self, key: str, data: Any, ttl: Optional[int] = None) -> bool:
        """Set arbitrary JSON value into Redis with TTL."""
        client = await self.get_client()
        if not client:
            return False
        try:
            ex_ttl = ttl or self.ttl
            await client.set(key, json.dumps(data), ex=ex_ttl)
            return True
        except Exception as e:
            logger.debug("[ActivePaperCache] Error writing key '%s': %s", key, e)
            return False

    async def delete_key(self, key: str) -> bool:
        """Delete key from Redis."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.delete(key)
            return True
        except Exception as e:
            logger.debug("[ActivePaperCache] Error deleting key '%s': %s", key, e)
            return False

    async def get_active_paper_id(self) -> Optional[str]:
        """Get ID of the currently active paper session."""
        client = await self.get_client()
        if not client:
            return None
        try:
            return await client.get(self._active_key())
        except Exception:
            return None

    async def set_active_paper(self, paper_id: str) -> bool:
        """Mark paper as the active session in Redis."""
        client = await self.get_client()
        if not client:
            return False
        try:
            await client.set(self._active_key(), paper_id, ex=self.ttl)
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Error setting active paper '%s': %s", paper_id, e)
            return False

    async def load_paper(
        self,
        paper_id: str,
        db: AsyncSession,
        extend_ttl: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Load paper context and chunks into Redis from SQLite on cache miss."""
        client = await self.get_client()

        # 1. Check if already cached
        if client:
            try:
                cached_meta = await self.get_paper(paper_id)
                if cached_meta:
                    if extend_ttl:
                        await client.expire(self._meta_key(paper_id), self.ttl)
                        await client.expire(self._chunks_key(paper_id), self.ttl)
                        await client.expire(self._context_key(paper_id), self.ttl)
                    await self.set_active_paper(paper_id)
                    return cached_meta
            except Exception as e:
                logger.warning("[ActivePaperCache] Cache check exception for '%s': %s", paper_id, e)

        # 2. Query persistent SQLite source of truth
        doc_stmt = select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id)
        doc_res = await db.execute(doc_stmt)
        paper_doc = doc_res.scalar_one_or_none()

        if not paper_doc:
            logger.info("[ActivePaperCache] Paper '%s' not found in SQLite.", paper_id)
            return None

        chunk_stmt = (
            select(PaperChunkModel)
            .where(PaperChunkModel.paper_id == paper_id)
            .order_by(PaperChunkModel.chunk_index)
        )
        chunk_res = await db.execute(chunk_stmt)
        chunks = chunk_res.scalars().all()

        meta_data = {
            "id": paper_doc.id,
            "title": paper_doc.title,
            "authors": paper_doc.authors_json or [],
            "abstract": paper_doc.abstract or "",
            "doi": paper_doc.doi,
            "arxiv_id": paper_doc.arxiv_id,
            "page_count": paper_doc.page_count,
            "metadata": paper_doc.metadata_json or {},
            "cached_at": time.time(),
        }

        # Text chunk cache no longer stores embedding vectors (stored in binary keys instead)
        chunks_data = [
            {
                "chunk_id": c.id,
                "paper_id": c.paper_id,
                "chunk_index": c.chunk_index,
                "content": c.content,
                "page_number": c.page_number,
                "section": c.section,
                "token_count": c.token_count,
                "embedding_model": getattr(c, "embedding_model", None),
                "embedding_dim": getattr(c, "embedding_dim", None),
                "metadata": c.metadata_json or {},
            }
            for c in chunks
        ]

        sections_set = list(dict.fromkeys(c.section for c in chunks if c.section))
        context_data = {
            "paper_id": paper_doc.id,
            "title": paper_doc.title,
            "abstract": paper_doc.abstract,
            "sections": sections_set,
            "chunk_count": len(chunks_data),
            "page_count": paper_doc.page_count,
        }

        # 3. Write into Redis cache
        if client:
            try:
                pipe = client.pipeline()
                pipe.set(self._meta_key(paper_id), json.dumps(meta_data), ex=self.ttl)
                pipe.set(self._chunks_key(paper_id), json.dumps(chunks_data), ex=self.ttl)
                pipe.set(self._context_key(paper_id), json.dumps(context_data), ex=self.ttl)
                pipe.set(self._active_key(), paper_id, ex=self.ttl)
                await pipe.execute()
                logger.info(
                    "[ActivePaperCache] Loaded paper '%s' into Redis (%d chunks, TTL=%ds)",
                    paper_id,
                    len(chunks_data),
                    self.ttl,
                )
            except Exception as e:
                logger.warning("[ActivePaperCache] Failed writing to Redis for '%s': %s", paper_id, e)

        return meta_data

    async def invalidate_paper(self, paper_id: str) -> bool:
        """Evict paper keys (text + binary emb*) from Redis and invalidate in-process PaperIndex."""
        try:
            from src.rag.index_cache import invalidate_index
            invalidate_index(paper_id)
        except Exception:
            pass

        client = await self.get_client()
        if not client:
            return False
        try:
            keys = [
                self._meta_key(paper_id),
                self._chunks_key(paper_id),
                self._context_key(paper_id),
                self._evidence_key(paper_id),
                self._reproduction_map_key(paper_id),
            ]
            await client.delete(*keys)

            # Evict all versioned binary embedding and BM25 keys matching paper:{id}:emb* / paper:{id}:bm25*
            bin_cli = await self.get_binary_client()
            if bin_cli and hasattr(bin_cli, "scan_iter"):
                to_del = []
                for pattern in (f"paper:{paper_id}:emb*", f"paper:{paper_id}:bm25*"):
                    to_del.extend([k async for k in bin_cli.scan_iter(match=pattern)])
                if to_del:
                    await bin_cli.delete(*to_del)

            active = await self.get_active_paper_id()
            if active == paper_id:
                await client.delete(self._active_key())

            logger.info("[ActivePaperCache] Evicted Redis cache for paper '%s'", paper_id)
            return True
        except Exception as e:
            logger.warning("[ActivePaperCache] Failed invalidating '%s': %s", paper_id, e)
            return False

    async def get_cache_status(self, paper_id: str) -> Dict[str, Any]:
        """Inspect development cache status, TTL, and active state."""
        client = await self.get_client()
        if not client:
            return {
                "paper_id": paper_id,
                "active": False,
                "cached": False,
                "ttl": -1,
                "redis_online": False,
            }
        try:
            cached = bool(await client.exists(self._meta_key(paper_id)))
            ttl = await client.ttl(self._meta_key(paper_id)) if cached else -1
            active_id = await client.get(self._active_key())
            return {
                "paper_id": paper_id,
                "active": active_id == paper_id,
                "cached": cached,
                "ttl": ttl,
                "redis_online": True,
            }
        except Exception as e:
            return {
                "paper_id": paper_id,
                "active": False,
                "cached": False,
                "ttl": -1,
                "redis_online": False,
                "error": str(e),
            }


_active_paper_cache_singleton: Optional[ActivePaperCache] = None


def get_active_paper_cache() -> ActivePaperCache:
    """Singleton getter for active paper cache."""
    global _active_paper_cache_singleton
    if _active_paper_cache_singleton is None:
        _active_paper_cache_singleton = ActivePaperCache()
    return _active_paper_cache_singleton
