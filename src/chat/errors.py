"""
src/chat/errors.py
File use: Structured error taxonomy and safe provider-exception classification for Research Chat endpoints.
- ChatErrorCode: String enum of canonical chat error codes (bad_key, rate_limited, timeout, provider_unavailable, provider_error, no_relevant_information, invalid_request).
- ChatError: Exception carrying code, safe user-facing message, optional provider name, retryable flag, and HTTP status code; to_dict() serializes the public error payload.
- _sanitize_provider_text: Redacts credential-like tokens and truncates raw provider text to 200 characters.
- classify_provider_exception: Maps provider/HTTP/network exceptions to a safe ChatError without leaking API keys or full response bodies.
"""

import asyncio
import re
from enum import Enum
from typing import Any, Dict, Optional

import httpx

from src.providers.base import (
    ProviderAuthenticationError,
    ProviderUnavailableException,
    RateLimitError,
)


class ChatErrorCode(str, Enum):
    bad_key = "bad_key"
    rate_limited = "rate_limited"
    timeout = "timeout"
    provider_unavailable = "provider_unavailable"
    provider_error = "provider_error"
    no_relevant_information = "no_relevant_information"
    invalid_request = "invalid_request"
    invalid_output = "invalid_output"
    context_too_large = "context_too_large"
    paper_not_found = "paper_not_found"


class ChatError(Exception):
    def __init__(
        self,
        code: ChatErrorCode,
        message: str,
        *,
        provider: Optional[str] = None,
        retryable: bool = True,
        http_status: int = 502,
    ) -> None:
        super().__init__(message)
        self.code = ChatErrorCode(code)
        self.message = message
        self.provider = provider
        self.retryable = retryable
        self.http_status = http_status

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "provider": self.provider,
            "retryable": self.retryable,
        }


_SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9_\-]{8,}|AIza[A-Za-z0-9_\-]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})", re.IGNORECASE)


def _sanitize_provider_text(raw: str, max_len: int = 200) -> str:
    cleaned = " ".join((raw or "").split())
    cleaned = _SECRET_RE.sub("[REDACTED]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def classify_provider_exception(exc: Exception, provider_name: Optional[str] = None) -> ChatError:
    """Classify a provider, HTTP, or network exception into a safe ChatError."""
    if isinstance(exc, ChatError):
        return exc

    prov = (provider_name or "").strip() or None
    prov_label = prov or "provider"

    status_code: Optional[int] = None
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        status_code = exc.response.status_code
    elif hasattr(exc, "status_code") and isinstance(getattr(exc, "status_code"), int):
        status_code = getattr(exc, "status_code")

    raw_msg = _sanitize_provider_text(str(exc))
    low = raw_msg.lower()

    # 1. Authentication / bad API key (401 / 403)
    if (
        isinstance(exc, ProviderAuthenticationError)
        or status_code in (401, 403)
        or any(tok in low for tok in ("http 401", "http 403", "status 401", "status 403", "invalid api key", "unauthorized", "forbidden", "authentication failed"))
    ):
        return ChatError(
            ChatErrorCode.bad_key,
            f"Authentication failed for {prov_label}. Please check your API key.",
            provider=prov,
            retryable=False,
            http_status=401,
        )

    # 2. Rate limiting (429)
    if (
        isinstance(exc, RateLimitError)
        or status_code == 429
        or any(tok in low for tok in ("http 429", "status 429", "rate limit", "too many requests", "quota exceeded"))
    ):
        return ChatError(
            ChatErrorCode.rate_limited,
            f"Rate limit exceeded for {prov_label}. Please wait and retry.",
            provider=prov,
            retryable=True,
            http_status=429,
        )

    # 3. Timeouts
    if (
        isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException))
        or "timed out" in low
        or "timeout" in low
    ):
        return ChatError(
            ChatErrorCode.timeout,
            f"Request to {prov_label} timed out. Please retry.",
            provider=prov,
            retryable=True,
            http_status=504,
        )

    # 4. Connection refused / provider unavailable
    if (
        isinstance(exc, (httpx.ConnectError, ConnectionError, ProviderUnavailableException))
        or any(tok in low for tok in ("connection refused", "connecterror", "not found in path", "unreachable", "failed to connect"))
    ):
        return ChatError(
            ChatErrorCode.provider_unavailable,
            f"{prov_label} is currently unavailable. Check that the service is running.",
            provider=prov,
            retryable=True,
            http_status=503,
        )

    # 5. Generic provider error
    detail = raw_msg or "Unexpected error"
    return ChatError(
        ChatErrorCode.provider_error,
        f"{prov_label} error: {detail}",
        provider=prov,
        retryable=True,
        http_status=502,
    )
