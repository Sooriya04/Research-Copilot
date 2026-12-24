"""
src/rag/vecstore.py
File use: Binary float32 embedding storage helpers and idempotent JSON->BLOB backfill job.
- vec_to_blob: Encodes a float sequence or ndarray as little-endian float32 bytes.
- blob_to_vec: Decodes raw little-endian float32 bytes into a 1D np.ndarray with strict byte-length validation.
- backfill_blobs: Single-flight batched migration converting chunks.embedding_json -> embedding_blob (skips legacy-unverified).
- count_remaining_backfill: Cheap count of eligible chunks still missing embedding_blob.
- startup_backfill_blobs: Non-fatal delayed startup task.
"""

import asyncio
import json
from typing import Any, Callable, Dict, Optional, Sequence, Union

import numpy as np
from sqlalchemy import and_, func, or_, select

from src.core.config import settings
from src.core.database import AsyncSessionLocal
from src.core.logger import logger
from src.core.models import PaperChunkModel

LEGACY_UNVERIFIED_MODEL = "legacy-unverified"
_backfill_lock = asyncio.Lock()


def vec_to_blob(vec: Union[Sequence[float], np.ndarray]) -> bytes:
    """Serialize a 1D float vector as raw little-endian float32 bytes."""
    arr = np.asarray(vec, dtype="<f4")
    if arr.ndim != 1 or arr.size == 0:
        raise ValueError("Vector must be a non-empty 1D sequence.")
    return arr.tobytes()


def blob_to_vec(blob: bytes, dim: int) -> np.ndarray:
    """Deserialize raw little-endian float32 bytes into a float32 1D numpy array."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise ValueError("Embedding blob must be bytes-like.")
    expected_len = int(dim) * 4
    if expected_len <= 0 or len(blob) != expected_len:
        raise ValueError(f"Invalid embedding blob length: expected {expected_len} bytes for dim={dim}, got {len(blob)}.")
    return np.frombuffer(blob, dtype="<f4").copy()


def _eligible_backfill_filter():
    return and_(
        PaperChunkModel.embedding_blob.is_(None),
        PaperChunkModel.embedding_json.is_not(None),
        or_(
            PaperChunkModel.embedding_model.is_(None),
            PaperChunkModel.embedding_model != LEGACY_UNVERIFIED_MODEL,
        ),
    )


async def count_remaining_backfill(session_factory: Optional[Callable[[], Any]] = None) -> int:
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as db:
            cnt = (
                await db.execute(select(func.count(PaperChunkModel.id)).where(_eligible_backfill_filter()))
            ).scalar_one()
            return int(cnt or 0)
    except Exception:
        return 0


async def backfill_blobs(
    session_factory: Optional[Callable[[], Any]] = None,
    batch: Optional[int] = None,
) -> Dict[str, int]:
    """Idempotently convert chunks.embedding_json -> embedding_blob in batches, skipping legacy-unverified."""
    factory = session_factory or AsyncSessionLocal
    batch_size = max(1, int(batch or getattr(settings, "rag_backfill_batch", 200)))
    converted = 0

    if _backfill_lock.locked():
        remaining = await count_remaining_backfill(factory)
        return {"converted": 0, "remaining": remaining}

    async with _backfill_lock:
        while True:
            async with factory() as db:
                rows = (
                    await db.execute(
                        select(
                            PaperChunkModel.id,
                            PaperChunkModel.embedding_json,
                            PaperChunkModel.embedding_dim,
                        )
                        .where(_eligible_backfill_filter())
                        .limit(batch_size)
                    )
                ).all()
                if not rows:
                    break

                batch_converted = 0
                for cid, raw_json, stored_dim in rows:
                    vec = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
                    if not isinstance(vec, list) or not vec:
                        continue
                    blob = vec_to_blob(vec)
                    chunk_obj = await db.get(PaperChunkModel, cid)
                    if chunk_obj is not None:
                        chunk_obj.embedding_blob = blob
                        if chunk_obj.embedding_dim is None:
                            chunk_obj.embedding_dim = len(vec)
                        batch_converted += 1

                await db.commit()
                converted += batch_converted
                if batch_converted == 0:
                    break

            # Yield control to the event loop between batches
            await asyncio.sleep(0)

    remaining = await count_remaining_backfill(factory)
    if converted:
        logger.info("[Vecstore] Backfilled %d embedding blobs (remaining=%d)", converted, remaining)
    return {"converted": converted, "remaining": remaining}


async def startup_backfill_blobs(delay_seconds: float = 20.0) -> None:
    """Non-fatal startup backfill converting existing JSON embeddings into float32 blobs."""
    try:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        await backfill_blobs()
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.warning("[Vecstore] Startup blob backfill skipped: %s", exc)
