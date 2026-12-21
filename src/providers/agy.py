import asyncio
import os
import shutil
import time
from typing import Any, AsyncGenerator, List, Optional

from antigravity_sdk import (
    AntigravityError,
    AsyncAntigravity,
    AuthenticationError as AgyAuthenticationError,
    AuthorizationError as AgyAuthorizationError,
    BinaryNotFoundError as AgyBinaryNotFoundError,
    ProcessStartError as AgyProcessStartError,
    ProcessTimeoutError as AgyProcessTimeoutError,
    RateLimitError as AgyRateLimitError,
)

from src.core.logger import logger
from src.providers.base import (
    BaseLLMProvider,
    ChatMessage,
    ProviderAuthenticationError,
    ProviderError,
    ProviderUnavailableException,
    RateLimitError as ProviderRateLimitError,
)

DEFAULT_AGY_MODEL = "gemini-4-hydrogen-medium"
FALLBACK_AGY_MODELS = [
    "gemini-4-hydrogen-medium",
    "gemini-4-hydrogen-high",
    "gemini-4-hydrogen-xhigh",
    "gemini-4-hydrogen-low",
]


def _format_messages(messages: List[ChatMessage], json_mode: bool = False) -> str:
    """Serialize ChatMessage list into a single prompt string for agy."""
    parts: List[str] = []
    for msg in messages:
        role = (msg.role if hasattr(msg, "role") else msg.get("role", "user")).strip().lower()
        content = msg.content if hasattr(msg, "content") else msg.get("content", "")
        if not content:
            continue
        if role == "system":
            parts.append(f"[System]\n{content}")
        elif role == "assistant":
            parts.append(f"[Assistant]\n{content}")
        else:
            parts.append(content)
    if json_mode:
        parts.append("Respond with valid JSON only.")
    return "\n\n".join(parts).strip()


def _map_agy_error(exc: Exception) -> ProviderError:
    """Map antigravity-sdk exceptions to Research-Copilot provider exceptions."""
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, AgyRateLimitError):
        return ProviderRateLimitError(str(exc))
    if isinstance(exc, (AgyAuthenticationError, AgyAuthorizationError)):
        return ProviderAuthenticationError(str(exc))
    if isinstance(exc, (AgyBinaryNotFoundError, AgyProcessStartError, AgyProcessTimeoutError)):
        return ProviderUnavailableException(str(exc))
    return ProviderError(f"Antigravity execution failed: {exc}")


class AgyProvider(BaseLLMProvider):
    """Antigravity (agy) headless CLI provider backed by antigravity-sdk."""

    unsupported_params: frozenset = frozenset({"temperature", "max_tokens"})

    def __init__(
        self,
        model: Optional[str] = None,
        agy_path: Optional[str] = None,
        timeout: float = 120.0,
        cwd: Optional[str] = None,
        default_model: Optional[str] = None,
    ):
        self.default_model = (
            model
            or default_model
            or os.getenv("AGY_MODEL")
            or DEFAULT_AGY_MODEL
        ).strip()
        self.model = self.default_model
        self.provider_name = "agy"
        raw_agy_path = (agy_path or os.getenv("AGY_PATH") or "").strip()
        self.agy_path: Optional[str] = raw_agy_path or None
        self.timeout = timeout
        self.cwd = cwd
        self._client: Optional[AsyncAntigravity] = None

    def _get_client(self) -> AsyncAntigravity:
        if self._client is None:
            self._client = AsyncAntigravity(
                default_model=self.default_model,
                default_cwd=self.cwd,
                agy_path=self.agy_path,
            )
        return self._client

    async def complete(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        temperature: float = 0.7,
        json_mode: bool = False,
        **kwargs: Any,
    ) -> str:
        target_model = (model or self.default_model).strip()
        prompt = _format_messages(messages, json_mode=json_mode)
        if not prompt:
            return ""
        try:
            coro = self._get_client().chat(
                prompt=prompt,
                model=target_model,
                cwd=kwargs.get("cwd", self.cwd),
                effort=kwargs.get("effort"),
            )
            if self.timeout and self.timeout > 0:
                resp = await asyncio.wait_for(coro, timeout=self.timeout)
            else:
                resp = await coro
            return resp.text
        except asyncio.TimeoutError as exc:
            logger.error("[AgyProvider] Timed out in complete() after %.1fs", self.timeout)
            raise ProviderUnavailableException(f"Antigravity request timed out after {self.timeout}s") from exc
        except AntigravityError as exc:
            logger.error("[AgyProvider] Antigravity error in complete(): %s", exc)
            raise _map_agy_error(exc) from exc
        except Exception as exc:
            logger.error("[AgyProvider] Unexpected error in complete(): %s", exc)
            raise ProviderError(f"Antigravity completion failed: {exc}") from exc

    async def stream_chat(
        self,
        messages: List[ChatMessage],
        model: Optional[str] = None,
        temperature: float = 0.7,
        **kwargs: Any,
    ) -> AsyncGenerator[str, None]:
        target_model = (model or self.default_model).strip()
        prompt = _format_messages(messages, json_mode=False)
        if not prompt:
            return
        try:
            async for delta in self._get_client().stream(
                prompt=prompt,
                model=target_model,
                cwd=kwargs.get("cwd", self.cwd),
                effort=kwargs.get("effort"),
            ):
                if delta:
                    yield delta
        except AntigravityError as exc:
            logger.error("[AgyProvider] Antigravity error in stream_chat(): %s", exc)
            raise _map_agy_error(exc) from exc
        except Exception as exc:
            logger.error("[AgyProvider] Unexpected error in stream_chat(): %s", exc)
            raise ProviderError(f"Antigravity streaming failed: {exc}") from exc

    async def list_models(self) -> List[str]:
        """Return supported Antigravity models via `agy models` with safe fallback."""
        try:
            models = await self._get_client().list_models()
            if models:
                return models
        except Exception:
            pass
        return list(FALLBACK_AGY_MODELS)

    async def test_connection(self, model: Optional[str] = None) -> dict:
        """Probe local agy CLI availability and available models."""
        target_model = (model or self.default_model).strip()
        start = time.perf_counter()
        if self.agy_path and (
            (os.path.isabs(self.agy_path) and not os.path.isfile(self.agy_path))
            or (not os.path.isabs(self.agy_path) and shutil.which(self.agy_path) is None)
        ):
            return {
                "success": False,
                "latency_ms": round((time.perf_counter() - start) * 1000, 2),
                "model": target_model,
                "error": f"Antigravity binary '{self.agy_path}' not found in PATH.",
            }
        try:
            probe_timeout = min(self.timeout, 30.0) if (self.timeout and self.timeout > 0) else 30.0
            models = await asyncio.wait_for(self._get_client().list_models(), timeout=probe_timeout)
            latency = round((time.perf_counter() - start) * 1000, 2)
            return {
                "success": True,
                "latency_ms": latency,
                "model": target_model,
                "message": f"Connected to Antigravity CLI ({len(models)} models available)",
                "models": models,
            }
        except Exception as exc:
            latency = round((time.perf_counter() - start) * 1000, 2)
            return {
                "success": False,
                "latency_ms": latency,
                "model": target_model,
                "error": f"Antigravity check failed: {exc}",
            }
