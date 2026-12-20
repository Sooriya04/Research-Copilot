"""
src/chat/history.py
File use: Pure conversation-history slicing and deterministic follow-up retrieval query expansion for Paper RAG.
- select_history: Drops system messages and returns the last max_turns user/assistant messages before the latest user message.
- build_retrieval_query: Prepends the prior user message (truncated to 200 chars) when the latest question is short or contains follow-up markers.
"""

import re
from typing import List

from src.core.logger import logger
from src.providers.base import ChatMessage

_FOLLOWUP_PATTERN = re.compile(
    r"\b(?:it|that|this|those|they|more|explain\s+further|what\s+about|and\s+the|why|how\s+so)\b",
    re.IGNORECASE,
)


def select_history(messages: List[ChatMessage], max_turns: int = 6) -> List[ChatMessage]:
    """Return up to max_turns user/assistant messages strictly before the latest user message."""
    if not messages or max_turns <= 0:
        return []

    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if (messages[idx].role or "").strip().lower() == "user":
            last_user_idx = idx
            break

    if last_user_idx <= 0:
        return []

    prior = [
        m
        for m in messages[:last_user_idx]
        if (m.role or "").strip().lower() in ("user", "assistant")
    ]
    return prior[-max_turns:]


def build_retrieval_query(question: str, history: List[ChatMessage]) -> str:
    """Expand short or referential follow-up questions with the previous user message for retrieval."""
    clean_q = (question or "").strip()
    if not clean_q or not history:
        return clean_q

    prev_user = ""
    for msg in reversed(history):
        if (msg.role or "").strip().lower() == "user" and (msg.content or "").strip():
            prev_user = msg.content.strip()
            break

    if not prev_user:
        return clean_q

    is_short = len(clean_q.split()) < 8
    has_followup_marker = bool(_FOLLOWUP_PATTERN.search(clean_q))

    if is_short or has_followup_marker:
        prefix = prev_user[:200].strip()
        combined = f"{prefix} {clean_q}".strip()
        logger.info("[ChatHistory] Follow-up retrieval query rewritten: '%s'", combined[:160])
        return combined

    return clean_q
