"""
src/chat/budget.py
File use: Token counting, model/provider context window lookup, and token-aware message/evidence trimming.
- count_tokens: Uses cached tiktoken cl100k_base encoder when importable, else math.ceil(len(text) / 4).
- CONTEXT_WINDOWS / get_context_window: Conservative model-substring and provider context window lookup with env/settings overrides.
- fit_messages: Trims oldest history pairs first, then lowest-ranked RAG evidence blocks ("--- SOURCE n ---"), raising ChatError(context_too_large) if still over budget.
"""

import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from src.chat.errors import ChatError, ChatErrorCode
from src.providers.base import ChatMessage

_ENCODER_UNSET = object()
_cached_encoder: Any = _ENCODER_UNSET


def _get_encoder() -> Any:
    global _cached_encoder
    if _cached_encoder is not _ENCODER_UNSET:
        return _cached_encoder
    try:
        import tiktoken  # type: ignore

        _cached_encoder = tiktoken.get_encoding("cl100k_base")
    except Exception:
        _cached_encoder = None
    return _cached_encoder


def count_tokens(text: Optional[str]) -> int:
    """Count tokens using tiktoken cl100k_base when available, else ceil(len / 4)."""
    if not text:
        return 0
    enc = _get_encoder()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception:
            pass
    return math.ceil(len(text) / 4)


# Conservative context window defaults (model substrings matched longest-first, then provider keys).
CONTEXT_WINDOWS: Dict[str, int] = {
    # Model-id substrings
    "claude-3": 200_000,
    "claude-4": 200_000,
    "gpt-4o": 128_000,
    "gpt-4-turbo": 128_000,
    "gemini-2.5": 1_048_576,
    "gemini-2.0": 1_048_576,
    "gemini-1.5": 1_048_576,
    "gemini-4": 32_768,
    "deepseek-reasoner": 65_536,
    "deepseek-chat": 65_536,
    "llama-3.3-70b": 131_072,
    "llama-3.1": 131_072,
    "qwen-2.5": 32_768,
    "mixtral-8x22b": 65_536,
    # Provider defaults
    "gemini": 32_768,
    "agy": 32_768,
    "ollama": 4_096,
    "local": 4_096,
    "local-openai": 4_096,
    "vllm": 4_096,
    "lmstudio": 4_096,
    "localai": 4_096,
    "groq": 8_192,
    "deepseek": 8_192,
    "openrouter": 8_192,
    "nvidia": 8_192,
    "openai": 8_192,
    "default": 8_192,
}

_MODEL_KEYS_SORTED = sorted(
    (
        k
        for k in CONTEXT_WINDOWS
        if k
        not in (
            "gemini",
            "agy",
            "ollama",
            "local",
            "local-openai",
            "vllm",
            "lmstudio",
            "localai",
            "groq",
            "deepseek",
            "openrouter",
            "nvidia",
            "openai",
            "default",
        )
    ),
    key=len,
    reverse=True,
)


def get_context_window_with_source(
    provider: Optional[str],
    model: Optional[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> Tuple[int, str]:
    """Resolve context window tokens and return (window, 'known' | 'default')."""
    env_override = (os.environ.get("CHAT_CONTEXT_WINDOW_OVERRIDE") or "").strip()
    if env_override:
        try:
            val = int(env_override)
            if val > 0:
                return val, "known"
        except ValueError:
            pass

    if isinstance(provider_config, dict):
        cfg_val = provider_config.get("context_window")
        if isinstance(cfg_val, int) and cfg_val > 0:
            return cfg_val, "known"

    m_low = (model or "").strip().lower()
    if m_low:
        for sub in _MODEL_KEYS_SORTED:
            if sub in m_low:
                return CONTEXT_WINDOWS[sub], "known"

    p_low = (provider or "").strip().lower()
    if p_low in CONTEXT_WINDOWS:
        return CONTEXT_WINDOWS[p_low], "default"

    return CONTEXT_WINDOWS["default"], "default"


def get_context_window(
    provider: Optional[str],
    model: Optional[str],
    provider_config: Optional[Dict[str, Any]] = None,
) -> int:
    """Resolve context window tokens from env override, provider config, model substring, or provider default."""
    window, _ = get_context_window_with_source(provider, model, provider_config)
    return window


def _estimate_messages_tokens(messages: List[ChatMessage]) -> int:
    total = 0
    for m in messages:
        total += count_tokens(m.content or "") + 4
    return total


_SOURCE_SPLIT_RE = re.compile(r"(?=--- SOURCE \d+ ---)")


def _drop_last_rag_source(user_content: str) -> Optional[str]:
    """Drop the final '--- SOURCE n ---' evidence block from a ContextBuilder user prompt."""
    if "--- SOURCE " not in user_content:
        return None
    parts = _SOURCE_SPLIT_RE.split(user_content)
    if len(parts) <= 1:
        return None

    prefix = parts[0]
    sources = parts[1:]
    # Preserve any trailing grounding footer after the last source block
    last_src = sources[-1]
    footer = ""
    footer_marker = "\n\nPlease provide an accurate, grounded answer"
    if footer_marker in last_src:
        idx = last_src.rfind(footer_marker)
        footer = last_src[idx:]
        sources[-1] = last_src[:idx]

    remaining = sources[:-1]
    if remaining:
        return prefix + "".join(remaining).rstrip() + footer
    return prefix.rstrip() + "\n[Evidence truncated to fit context window.]" + footer


def fit_messages(
    messages: List[ChatMessage],
    window: int,
    reserve_output: int,
) -> Tuple[List[ChatMessage], Dict[str, Any]]:
    """Trim oldest history turns, then trailing RAG sources, to fit within window - reserve_output - 256."""
    budget = window - reserve_output - 256
    if budget <= 0:
        raise ChatError(
            ChatErrorCode.context_too_large,
            "This conversation is too long for the selected model. Start a new chat or pick a model with a larger context.",
            retryable=False,
            http_status=413,
        )

    system_msgs: List[ChatMessage] = [m for m in messages if (m.role or "").lower() == "system"]
    non_system: List[ChatMessage] = [m for m in messages if (m.role or "").lower() != "system"]

    final_user_idx = -1
    for i in range(len(non_system) - 1, -1, -1):
        if (non_system[i].role or "").lower() == "user":
            final_user_idx = i
            break

    if final_user_idx >= 0:
        history_msgs = list(non_system[:final_user_idx])
        final_msgs = list(non_system[final_user_idx:])
    else:
        history_msgs = list(non_system[:-1]) if len(non_system) > 1 else []
        final_msgs = list(non_system[-1:]) if non_system else []

    history_dropped = 0
    sources_dropped = 0

    current = system_msgs + history_msgs + final_msgs
    while history_msgs and _estimate_messages_tokens(current) > budget:
        # Drop oldest user+assistant pair when available, else drop oldest single message
        if (
            len(history_msgs) >= 2
            and (history_msgs[0].role or "").lower() == "user"
            and (history_msgs[1].role or "").lower() == "assistant"
        ):
            history_msgs = history_msgs[2:]
            history_dropped += 2
        else:
            history_msgs = history_msgs[1:]
            history_dropped += 1
        current = system_msgs + history_msgs + final_msgs

    if _estimate_messages_tokens(current) > budget and final_msgs:
        target = final_msgs[0]
        content = target.content or ""
        while _estimate_messages_tokens(system_msgs + [ChatMessage(role=target.role, content=content)] + final_msgs[1:]) > budget:
            trimmed = _drop_last_rag_source(content)
            if trimmed is None or trimmed == content:
                break
            content = trimmed
            sources_dropped += 1
        final_msgs[0] = ChatMessage(role=target.role, content=content)
        current = system_msgs + history_msgs + final_msgs

    prompt_tokens_est = _estimate_messages_tokens(current)
    if prompt_tokens_est > budget:
        raise ChatError(
            ChatErrorCode.context_too_large,
            "This conversation is too long for the selected model. Start a new chat or pick a model with a larger context.",
            retryable=False,
            http_status=413,
        )

    return current, {
        "history_dropped": history_dropped,
        "sources_dropped": sources_dropped,
        "prompt_tokens_est": prompt_tokens_est,
        "window": window,
    }
