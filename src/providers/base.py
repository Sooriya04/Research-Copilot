"""
src/providers/base.py
File use: Base LLM provider interface, Usage dataclass, provider exception types, and shared OpenAI-compatible usage-capturing HTTP helpers.
- ChatMessage: Role/content message schema.
- Usage: Token usage container (prompt_tokens, completion_tokens).
- BaseLLMProvider: Abstract LLM interface with default complete_ex() and stream_chat_ex() wrappers.
- extract_openai_usage / openai_complete_ex / openai_stream_chat_ex: Shared OpenAI-compatible completion/streaming helpers with stream_options include_usage + HTTP 400 retry fallback.
"""

import abc
from dataclasses import dataclass
import json
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union
import httpx
from pydantic import BaseModel

class ChatMessage(BaseModel):
    role: str  # system, user, assistant
    content: str


@dataclass
class Usage:
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


class ProviderError(Exception):
    """Base exception for LLM provider errors."""
    pass


class ProviderUnavailableException(ProviderError):
    """Raised when the LLM provider is unreachable or down."""
    pass


class ProviderAuthenticationError(ProviderError):
    """Raised when API key or authentication fails."""
    pass


class RateLimitError(ProviderError):
    """Raised when provider rate limit is exceeded."""
    pass


def extract_openai_usage(data: Optional[Dict[str, Any]]) -> Optional[Usage]:
    """Extract Usage(prompt_tokens, completion_tokens) from an OpenAI-compatible JSON object."""
    if not isinstance(data, dict):
        return None
    u = data.get("usage")
    if not isinstance(u, dict):
        return None
    pt = u.get("prompt_tokens")
    ct = u.get("completion_tokens")
    if pt is None and ct is None:
        return None
    return Usage(
        prompt_tokens=int(pt) if pt is not None else None,
        completion_tokens=int(ct) if ct is not None else None,
    )


async def openai_complete_ex(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    *,
    provider_label: str = "OpenAI-compatible",
    timeout: float = 60.0,
) -> Tuple[str, Optional[Usage]]:
    """POST /chat/completions returning (text, Usage | None)."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in (401, 403):
                raise ProviderAuthenticationError(f"{provider_label} authentication failed (HTTP {resp.status_code}): {resp.text}")
            if resp.status_code == 429:
                raise RateLimitError(f"{provider_label} rate limit exceeded (HTTP 429): {resp.text}")
            if resp.status_code != 200:
                raise ProviderError(f"{provider_label} error (HTTP {resp.status_code}): {resp.text}")
            data = resp.json()
            text = data["choices"][0]["message"]["content"]
            return text, extract_openai_usage(data)
    except httpx.HTTPError as exc:
        raise ProviderUnavailableException(f"{provider_label} unreachable at {url}: {exc}") from exc


async def openai_stream_chat_ex(
    url: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    *,
    provider_label: str = "OpenAI-compatible",
    timeout: float = 90.0,
) -> AsyncGenerator[Union[str, Usage], None]:
    """Stream /chat/completions with stream_options.include_usage=True, retrying once without it on HTTP 400."""
    body_with_usage = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    body_without_usage = {k: v for k, v in payload.items() if k != "stream_options"}
    body_without_usage["stream"] = True

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt_idx, attempt_body in enumerate((body_with_usage, body_without_usage)):
                async with client.stream("POST", url, headers=headers, json=attempt_body) as response:
                    if response.status_code == 400 and attempt_idx == 0:
                        await response.aread()
                        continue
                    if response.status_code in (401, 403):
                        raw = (await response.aread()).decode("utf-8", errors="ignore")
                        raise ProviderAuthenticationError(f"{provider_label} authentication failed (HTTP {response.status_code}): {raw}")
                    if response.status_code == 429:
                        raw = (await response.aread()).decode("utf-8", errors="ignore")
                        raise RateLimitError(f"{provider_label} rate limit exceeded (HTTP 429): {raw}")
                    if response.status_code != 200:
                        raw = (await response.aread()).decode("utf-8", errors="ignore")
                        raise ProviderError(f"{provider_label} streaming error (HTTP {response.status_code}): {raw}")

                    final_usage: Optional[Usage] = None
                    async for line in response.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw)
                        except Exception:
                            continue
                        u = extract_openai_usage(chunk)
                        if u is not None:
                            final_usage = u
                        choices = chunk.get("choices") or []
                        if choices:
                            delta = (choices[0].get("delta") or {}).get("content", "")
                            if delta:
                                yield delta
                    if final_usage is not None:
                        yield final_usage
                    return
    except httpx.HTTPError as exc:
        raise ProviderUnavailableException(f"{provider_label} streaming unreachable at {url}: {exc}") from exc


class BaseLLMProvider(abc.ABC):
    """Abstract interface for LLM chat completion & streaming."""

    unsupported_params: frozenset = frozenset()
    reports_real_usage: bool = False

    @abc.abstractmethod
    async def complete(self, messages: List[ChatMessage], model: Optional[str] = None, temperature: float = 0.7, **kwargs: Any) -> str:
        """Generate non-streaming text completion."""
        pass

    @abc.abstractmethod
    async def stream_chat(
        self, messages: List[ChatMessage], model: Optional[str] = None, temperature: float = 0.7, **kwargs: Any
    ) -> AsyncGenerator[str, None]:
        """Stream completion tokens as Server-Sent Events."""
        pass

    async def complete_ex(
        self, messages: List[ChatMessage], model: Optional[str] = None, temperature: float = 0.7, **kwargs: Any
    ) -> Tuple[str, Optional[Usage]]:
        """Generate completion returning (text, Usage | None). Default wraps complete()."""
        text = await self.complete(messages, model=model, temperature=temperature, **kwargs)
        return text, None

    async def stream_chat_ex(
        self, messages: List[ChatMessage], model: Optional[str] = None, temperature: float = 0.7, **kwargs: Any
    ) -> AsyncGenerator[Union[str, Usage], None]:
        """Stream text chunks and optional final Usage. Default wraps stream_chat()."""
        async for delta in self.stream_chat(messages, model=model, temperature=temperature, **kwargs):
            yield delta
