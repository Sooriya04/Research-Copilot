"""
src/chat/limits.py
File use: Centralized request size and parameter range limits for Research Chat endpoints.
- Constants: MAX_MESSAGES_COUNT, MAX_MESSAGE_CONTENT_CHARS, MAX_TOTAL_MESSAGES_CHARS, MAX_WORKSPACE_MEMORIES_CHARS, MAX_THREAD_SYSTEM_PROMPT_CHARS, temperature/max_tokens bounds.
- validate_chat_request_limits: Validates messages, workspace_memories, temperature, and max_tokens, returning a ChatError(invalid_request) on violation.
"""

import json
from typing import Any, Dict, List, Optional

from src.chat.errors import ChatError, ChatErrorCode

MAX_MESSAGES_COUNT = 200
MAX_MESSAGE_CONTENT_CHARS = 50_000
MAX_TOTAL_MESSAGES_CHARS = 400_000
MAX_WORKSPACE_MEMORIES_CHARS = 20_000
MAX_THREAD_SYSTEM_PROMPT_CHARS = 4_000

MIN_TEMPERATURE = 0.0
MAX_TEMPERATURE = 2.0
MIN_MAX_TOKENS = 16
MAX_MAX_TOKENS = 32_768


def validate_chat_request_limits(
    messages: Optional[List[Any]],
    *,
    workspace_memories: Optional[List[Dict[str, Any]]] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
) -> Optional[ChatError]:
    """Validate chat request payload limits and generation parameter bounds."""
    if messages is not None:
        if len(messages) > MAX_MESSAGES_COUNT:
            return ChatError(
                ChatErrorCode.invalid_request,
                f"Too many messages (max {MAX_MESSAGES_COUNT})",
                retryable=False,
                http_status=400,
            )
        total_chars = 0
        for m in messages:
            content = getattr(m, "content", None)
            if content is None and isinstance(m, dict):
                content = m.get("content")
            c_len = len(content or "")
            if c_len > MAX_MESSAGE_CONTENT_CHARS:
                return ChatError(
                    ChatErrorCode.invalid_request,
                    f"Message too long (max {MAX_MESSAGE_CONTENT_CHARS:,} characters)",
                    retryable=False,
                    http_status=400,
                )
            total_chars += c_len
        if total_chars > MAX_TOTAL_MESSAGES_CHARS:
            return ChatError(
                ChatErrorCode.invalid_request,
                f"Conversation too long (max {MAX_TOTAL_MESSAGES_CHARS:,} total characters)",
                retryable=False,
                http_status=400,
            )

    if workspace_memories:
        try:
            mem_size = len(json.dumps(workspace_memories, default=str))
        except Exception:
            mem_size = sum(len(str(m)) for m in workspace_memories)
        if mem_size > MAX_WORKSPACE_MEMORIES_CHARS:
            return ChatError(
                ChatErrorCode.invalid_request,
                f"Workspace memories too large (max {MAX_WORKSPACE_MEMORIES_CHARS:,} characters)",
                retryable=False,
                http_status=400,
            )

    if temperature is not None and not (MIN_TEMPERATURE <= float(temperature) <= MAX_TEMPERATURE):
        return ChatError(
            ChatErrorCode.invalid_request,
            f"temperature must be between {MIN_TEMPERATURE} and {MAX_TEMPERATURE}",
            retryable=False,
            http_status=400,
        )

    if max_tokens is not None and not (MIN_MAX_TOKENS <= int(max_tokens) <= MAX_MAX_TOKENS):
        return ChatError(
            ChatErrorCode.invalid_request,
            f"max_tokens must be between {MIN_MAX_TOKENS} and {MAX_MAX_TOKENS}",
            retryable=False,
            http_status=400,
        )

    return None
