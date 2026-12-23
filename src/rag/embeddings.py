"""
src/rag/embeddings.py
File use: Honest embedding client for Ollama with shared HTTP pool, batch /api/embed (+ /api/embeddings 404 fallback), dimension detection, health caching, and circuit breaker.
- EmbeddingUnavailable: Raised on any embedding failure (unreachable, model_missing, timeout, bad_response) — zero fake fallback vectors.
- EmbedderHealth: Status snapshot returned by health() for retrieval mode selection and /api/v1/rag/embedding-status.
- OllamaEmbeddingProvider: Shared httpx.AsyncClient, batches of 16, 404 fallback concurrency 4, 3-failure / 20s circuit breaker with half-open recovery.
- get_embedding_provider: Singleton factory honoring settings.embedding_model and settings.ollama_base_url.
"""

import abc
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, Dict, List, Optional

import httpx

from src.core.config import settings
from src.core.logger import logger

MAX_EMBED_INPUT_CHARS = 4000
BREAKER_FAILURE_THRESHOLD = 3
BREAKER_OPEN_SECONDS = 20.0
HEALTH_CACHE_OK_SECONDS = 15.0
HEALTH_CACHE_FAIL_SECONDS = 5.0
FALLBACK_PER_TEXT_CONCURRENCY = 4


class EmbeddingUnavailable(Exception):
    """Raised when real embeddings cannot be obtained from the embedding backend."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason  # "unreachable" | "model_missing" | "timeout" | "bad_response"
        self.message = message


@dataclass
class EmbedderHealth:
    available: bool
    model: str
    dim: Optional[int]
    last_error: Optional[Dict[str, str]]
    checked_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "model": self.model,
            "dim": self.dim,
            "last_error": self.last_error,
            "checked_at": self.checked_at,
        }


class BaseEmbeddingProvider(abc.ABC):
    """Abstract interface for text embedding models."""

    @abc.abstractmethod
    async def embed_text(self, text: str) -> List[float]:
        """Generate vector embedding for a single text, or raise EmbeddingUnavailable."""
        pass

    @abc.abstractmethod
    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """Generate vector embeddings for a batch of texts (all-or-nothing), or raise EmbeddingUnavailable."""
        pass


def _is_model_missing_error(status_code: int, body_text: str) -> bool:
    low = (body_text or "").lower()
    if "not found" in low and ("model" in low or "try pulling" in low or "pull" in low):
        return True
    if status_code == 404 and "model" in low:
        return True
    return False


class OllamaEmbeddingProvider(BaseEmbeddingProvider):
    """Ollama local embedding client (defaults to nomic-embed-text) with zero fake fallback vectors."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        dim: Optional[int] = None,
        batch_size: Optional[int] = None,
        read_timeout: Optional[float] = None,
        client: Optional[httpx.AsyncClient] = None,
    ):
        raw_url = base_url or settings.ollama_base_url or "http://localhost:11434"
        self.base_url = raw_url.rstrip("/")
        self.model = model or getattr(settings, "embedding_model", "nomic-embed-text")
        self.model_name = self.model
        # Dimension is detected from real responses (config embedding_dim is only a hint).
        self._dim_hint: Optional[int] = dim if dim is not None else getattr(settings, "embedding_dim", None)
        self.dim: Optional[int] = None
        self.batch_size = max(1, int(batch_size or getattr(settings, "embedding_batch_size", 16)))
        self.read_timeout = float(read_timeout or getattr(settings, "embedding_timeout_read", 30.0))
        self._client: Optional[httpx.AsyncClient] = client
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._owns_client: bool = client is None

        # Circuit breaker & health cache state
        self._consecutive_failures: int = 0
        self._breaker_open_until: float = 0.0
        self._last_error: Optional[Dict[str, str]] = None
        self._last_health: Optional[EmbedderHealth] = None
        self._last_health_at: float = 0.0
        self._batch_endpoint_missing: bool = False

    def _get_client(self) -> httpx.AsyncClient:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if (
            self._client is not None
            and self._owns_client
            and self._client_loop is not None
            and (self._client_loop is not running_loop or self._client_loop.is_closed())
        ):
            self._client = None
            self._client_loop = None
        if self._client is None:
            timeout = httpx.Timeout(connect=3.0, read=self.read_timeout, write=10.0, pool=5.0)
            self._client = httpx.AsyncClient(timeout=timeout)
            self._client_loop = running_loop
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _record_success(self, detected_dim: int) -> None:
        self._consecutive_failures = 0
        self._breaker_open_until = 0.0
        self._last_error = None
        if self.dim is None:
            self.dim = detected_dim

    def _record_failure(self, err: EmbeddingUnavailable) -> None:
        self._consecutive_failures += 1
        self._last_error = {"reason": err.reason, "message": err.message}
        if self._consecutive_failures >= BREAKER_FAILURE_THRESHOLD:
            self._breaker_open_until = time.monotonic() + BREAKER_OPEN_SECONDS
            logger.warning(
                "[OllamaEmbeddingProvider] Circuit breaker opened for %.0fs after %d failures (%s)",
                BREAKER_OPEN_SECONDS,
                self._consecutive_failures,
                err.reason,
            )

    def _check_breaker(self) -> None:
        now = time.monotonic()
        if self._breaker_open_until > now:
            msg = (self._last_error or {}).get("message") or f"Embedding server unavailable at {self.base_url}"
            reason = (self._last_error or {}).get("reason") or "unreachable"
            raise EmbeddingUnavailable(reason if reason == "model_missing" else "unreachable", msg)

    def _validate_vector(self, raw_vec: Any) -> List[float]:
        if not isinstance(raw_vec, list) or not raw_vec:
            raise EmbeddingUnavailable("bad_response", "Embedding response returned an empty or invalid vector.")
        try:
            vec = [float(x) for x in raw_vec]
        except Exception as exc:
            raise EmbeddingUnavailable("bad_response", f"Embedding vector contained non-numeric values: {exc}") from exc
        if self.dim is not None and len(vec) != self.dim:
            raise EmbeddingUnavailable(
                "bad_response",
                f"Embedding dimension mismatch: expected {self.dim}, got {len(vec)}.",
            )
        return vec

    def _classify_http_error(self, status_code: int, body_text: str) -> EmbeddingUnavailable:
        if _is_model_missing_error(status_code, body_text):
            return EmbeddingUnavailable(
                "model_missing",
                f"Embedding model '{self.model}' isn't installed. Run: ollama pull {self.model}",
            )
        return EmbeddingUnavailable(
            "bad_response",
            f"Embedding request failed with HTTP {status_code}: {(body_text or '')[:160]}",
        )

    async def _embed_single_legacy(self, clean_text: str) -> List[float]:
        client = self._get_client()
        try:
            resp = await client.post(
                f"{self.base_url}/api/embeddings",
                json={"model": self.model, "prompt": clean_text},
            )
        except httpx.TimeoutException as exc:
            raise EmbeddingUnavailable("timeout", f"Embedding request timed out after {self.read_timeout}s.") from exc
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailable("unreachable", f"Embedding server unreachable at {self.base_url}: {exc}") from exc

        if resp.status_code != 200:
            raise self._classify_http_error(resp.status_code, resp.text)

        try:
            data = resp.json()
        except Exception as exc:
            raise EmbeddingUnavailable("bad_response", f"Invalid JSON from /api/embeddings: {exc}") from exc

        return self._validate_vector(data.get("embedding"))

    async def _embed_chunk_batch(self, batch_texts: List[str]) -> List[List[float]]:
        client = self._get_client()
        if not self._batch_endpoint_missing:
            try:
                resp = await client.post(
                    f"{self.base_url}/api/embed",
                    json={"model": self.model, "input": batch_texts},
                )
            except httpx.TimeoutException as exc:
                raise EmbeddingUnavailable("timeout", f"Embedding request timed out after {self.read_timeout}s.") from exc
            except httpx.HTTPError as exc:
                raise EmbeddingUnavailable("unreachable", f"Embedding server unreachable at {self.base_url}: {exc}") from exc

            if resp.status_code == 404 and not _is_model_missing_error(resp.status_code, resp.text):
                # Older Ollama versions only expose /api/embeddings
                self._batch_endpoint_missing = True
                logger.info("[OllamaEmbeddingProvider] /api/embed returned 404; falling back to /api/embeddings")
            elif resp.status_code != 200:
                raise self._classify_http_error(resp.status_code, resp.text)
            else:
                try:
                    data = resp.json()
                except Exception as exc:
                    raise EmbeddingUnavailable("bad_response", f"Invalid JSON from /api/embed: {exc}") from exc

                raw_list = data.get("embeddings")
                if not isinstance(raw_list, list) or len(raw_list) != len(batch_texts):
                    raise EmbeddingUnavailable(
                        "bad_response",
                        f"/api/embed returned {len(raw_list) if isinstance(raw_list, list) else 'invalid'} vectors for {len(batch_texts)} inputs.",
                    )
                vectors = [self._validate_vector(v) for v in raw_list]
                if self.dim is None and vectors:
                    self.dim = len(vectors[0])
                # Confirm all vectors in the same batch share the detected dim
                for v in vectors:
                    if len(v) != self.dim:
                        raise EmbeddingUnavailable(
                            "bad_response",
                            f"Embedding dimension mismatch inside batch: expected {self.dim}, got {len(v)}.",
                        )
                return vectors

        # Fallback to /api/embeddings with concurrency <= 4 through the same shared client
        sem = asyncio.Semaphore(FALLBACK_PER_TEXT_CONCURRENCY)

        async def _one(t: str) -> List[float]:
            async with sem:
                return await self._embed_single_legacy(t)

        vectors = await asyncio.gather(*(_one(t) for t in batch_texts))
        if self.dim is None and vectors:
            self.dim = len(vectors[0])
        for v in vectors:
            if len(v) != self.dim:
                raise EmbeddingUnavailable(
                    "bad_response",
                    f"Embedding dimension mismatch: expected {self.dim}, got {len(v)}.",
                )
        return list(vectors)

    async def embed_text(self, text: str) -> List[float]:
        """Generate a real vector for a single text, or raise EmbeddingUnavailable."""
        self._check_breaker()
        clean_text = (text or "").strip()[:MAX_EMBED_INPUT_CHARS] or " "
        try:
            vectors = await self._embed_chunk_batch([clean_text])
            vec = vectors[0]
            self._record_success(len(vec))
            return vec
        except EmbeddingUnavailable as exc:
            self._record_failure(exc)
            raise

    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """All-or-nothing batch embedding. Raises EmbeddingUnavailable if any batch fails."""
        if not texts:
            return []
        self._check_breaker()
        sanitized = [(t or "").strip()[:MAX_EMBED_INPUT_CHARS] or " " for t in texts]
        all_vectors: List[List[float]] = []
        try:
            for start in range(0, len(sanitized), self.batch_size):
                sub = sanitized[start : start + self.batch_size]
                vecs = await self._embed_chunk_batch(sub)
                all_vectors.extend(vecs)
            if all_vectors:
                self._record_success(len(all_vectors[0]))
            return all_vectors
        except EmbeddingUnavailable as exc:
            self._record_failure(exc)
            raise

    async def health(self, *, force: bool = False) -> EmbedderHealth:
        """Cached embedder health probe (15s TTL when OK, 5s when failing)."""
        now = time.monotonic()
        if not force and self._last_health is not None:
            ttl = HEALTH_CACHE_OK_SECONDS if self._last_health.available else HEALTH_CACHE_FAIL_SECONDS
            if (now - self._last_health_at) < ttl:
                return self._last_health

        checked_at = datetime.now(timezone.utc).isoformat()
        try:
            vec = await self.embed_text("ping")
            snap = EmbedderHealth(
                available=True,
                model=self.model_name,
                dim=self.dim or len(vec),
                last_error=None,
                checked_at=checked_at,
            )
        except EmbeddingUnavailable as exc:
            snap = EmbedderHealth(
                available=False,
                model=self.model_name,
                dim=self.dim,
                last_error={"reason": exc.reason, "message": exc.message},
                checked_at=checked_at,
            )

        self._last_health = snap
        self._last_health_at = time.monotonic()
        return snap


_embedding_provider_singleton: Optional[BaseEmbeddingProvider] = None


def get_embedding_provider() -> BaseEmbeddingProvider:
    """Singleton factory for embedding provider based on configuration."""
    global _embedding_provider_singleton
    if _embedding_provider_singleton is None:
        _embedding_provider_singleton = OllamaEmbeddingProvider()
    return _embedding_provider_singleton
