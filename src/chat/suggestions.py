"""
src/chat/suggestions.py
File use: Best-effort follow-up question suggestions for assistant chat messages (Task 10a).
- extract_cited_paper_titles: Deduplicates up to 4 cited paper titles from citations_json.
- should_skip_suggestions: Skips guard answers, partial/stopped answers, and answers shorter than 80 chars.
- build_suggestion_prompt: Builds system/user ChatMessage pair with truncated answer, user question, and cited titles.
- parse_and_normalize_suggestions: Defensively parses JSON array (with fence stripping + line-split fallback), normalizes, deduplicates, and filters near-duplicates of the user question.
- build_template_fallback: Deterministic up-to-2 question fallback using cited paper titles.
- generate_suggestions: Applies TTL cache (30m), single-flight lock per message id, global rate guard (1/2s), fit_messages budgeting, 8s hard timeout, and classified error handling.
"""

import asyncio
from collections import OrderedDict
import difflib
import hashlib
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from src.chat.budget import fit_messages, get_context_window
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.core.logger import logger
from src.providers.base import ChatMessage

SUGGESTION_TIMEOUT_SECONDS = 8.0
SUGGESTION_CACHE_TTL_SECONDS = 1800.0
SUGGESTION_RATE_INTERVAL_SECONDS = 2.0
MAX_SUGGESTION_CACHE_ENTRIES = 512
MAX_ANSWER_CHARS = 6000
MIN_ANSWER_CHARS = 80
MAX_SUGGESTION_CHARS = 140
MAX_CITED_TITLES = 4

_GUARD_PREFIXES = (
    "i couldn't find enough information about this in the paper",
    "i couldn't find enough information about this in the selected papers",
)

# In-memory state (no DB persistence)
_SUGGESTION_CACHE: "OrderedDict[Tuple[int, int, str], Tuple[float, List[str]]]" = OrderedDict()
_MESSAGE_LOCKS: Dict[int, asyncio.Lock] = {}
_MESSAGE_LOCK_WAITERS: Dict[int, int] = {}
_LAST_LLM_CALL_TS: float = 0.0
_RATE_LOCK: Optional[asyncio.Lock] = None


def reset_suggestions_state() -> None:
    """Clear cache, locks, and rate-limiter state (used by unit tests)."""
    global _LAST_LLM_CALL_TS, _RATE_LOCK
    _SUGGESTION_CACHE.clear()
    _MESSAGE_LOCKS.clear()
    _MESSAGE_LOCK_WAITERS.clear()
    _LAST_LLM_CALL_TS = 0.0
    _RATE_LOCK = None


def _cache_get(cache_key: Tuple[int, int, str]) -> Optional[List[str]]:
    cached = _SUGGESTION_CACHE.get(cache_key)
    if not cached:
        return None
    if (time.monotonic() - cached[0]) >= SUGGESTION_CACHE_TTL_SECONDS:
        _SUGGESTION_CACHE.pop(cache_key, None)
        return None
    _SUGGESTION_CACHE.move_to_end(cache_key)
    return list(cached[1])


def _cache_set(cache_key: Tuple[int, int, str], suggestions: List[str]) -> None:
    now = time.monotonic()
    expired = [
        k for k, (ts, _) in _SUGGESTION_CACHE.items()
        if (now - ts) >= SUGGESTION_CACHE_TTL_SECONDS
    ]
    for k in expired:
        _SUGGESTION_CACHE.pop(k, None)
    _SUGGESTION_CACHE[cache_key] = (now, list(suggestions))
    _SUGGESTION_CACHE.move_to_end(cache_key)
    while len(_SUGGESTION_CACHE) > MAX_SUGGESTION_CACHE_ENTRIES:
        _SUGGESTION_CACHE.popitem(last=False)


def _acquire_message_lock_entry(message_id: int) -> asyncio.Lock:
    lock = _MESSAGE_LOCKS.get(message_id)
    if lock is None:
        lock = asyncio.Lock()
        _MESSAGE_LOCKS[message_id] = lock
    _MESSAGE_LOCK_WAITERS[message_id] = _MESSAGE_LOCK_WAITERS.get(message_id, 0) + 1
    return lock


def _release_message_lock_entry(message_id: int, lock: asyncio.Lock) -> None:
    remaining = _MESSAGE_LOCK_WAITERS.get(message_id, 0) - 1
    if remaining <= 0:
        _MESSAGE_LOCK_WAITERS.pop(message_id, None)
        if not lock.locked():
            _MESSAGE_LOCKS.pop(message_id, None)
    else:
        _MESSAGE_LOCK_WAITERS[message_id] = remaining


def _get_rate_lock() -> asyncio.Lock:
    global _RATE_LOCK
    if _RATE_LOCK is None:
        _RATE_LOCK = asyncio.Lock()
    return _RATE_LOCK


def _content_hash(content: str) -> str:
    return hashlib.sha256((content or "").encode("utf-8", errors="ignore")).hexdigest()[:16]


def extract_cited_paper_titles(citations: Any, limit: int = MAX_CITED_TITLES) -> List[str]:
    """Extract up to `limit` unique paper titles from citations_json."""
    if not isinstance(citations, list):
        return []
    titles: List[str] = []
    seen: set[str] = set()
    for c in citations:
        if not isinstance(c, dict):
            continue
        raw = str(c.get("paper_title") or c.get("title") or "").strip()
        if not raw:
            continue
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        titles.append(raw)
        if len(titles) >= limit:
            break
    return titles


def should_skip_suggestions(content: str, mode: Optional[str]) -> bool:
    """Return True when suggestions should be skipped without calling the LLM."""
    text = (content or "").strip()
    if len(text) < MIN_ANSWER_CHARS:
        return True
    mode_l = (mode or "").lower()
    if "partial" in mode_l or "no_relevant_information" in mode_l:
        return True
    text_l = text.lower()
    if any(text_l.startswith(prefix) for prefix in _GUARD_PREFIXES):
        return True
    return False


def build_suggestion_prompt(
    last_user_question: str,
    answer_text: str,
    paper_titles: List[str],
    count: int,
) -> List[ChatMessage]:
    """Build system + user messages requesting exactly `count` follow-up questions as a JSON array."""
    system_text = (
        f"Generate exactly {count} short follow-up questions (maximum 90 characters each, "
        "no numbering, no surrounding quotes) that a researcher would plausibly ask next. "
        "Each question must be answerable from the same paper(s) or clearly marked exploratory. "
        "Vary the angles across the questions: one clarifying, one deeper/technical, and one "
        "comparative or limitation-oriented (as count permits). "
        "Match the language of the user's question. "
        "Output ONLY a valid JSON array of strings with no extra commentary."
    )
    truncated_answer = (answer_text or "")[:MAX_ANSWER_CHARS]
    parts = [f"User question:\n{(last_user_question or '').strip()}"]
    if paper_titles:
        parts.append("Cited papers:\n" + "\n".join(f"- {t}" for t in paper_titles[:MAX_CITED_TITLES]))
    parts.append(f"Assistant answer:\n{truncated_answer}")
    return [
        ChatMessage(role="system", content=system_text),
        ChatMessage(role="user", content="\n\n".join(parts)),
    ]


def strip_code_fences(text: str) -> str:
    """Strip leading/trailing markdown code fences (``` or ```json)."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _extract_raw_candidates(raw_text: str) -> Tuple[List[str], bool]:
    """Extract candidate strings from JSON array (preferred) or line-split fallback."""
    cleaned = strip_code_fences(raw_text)
    if not cleaned:
        return [], False

    # Try direct JSON parse or extracting first [...] array
    match = re.search(r"\[[\s\S]*\]", cleaned)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                return [str(x) for x in parsed if isinstance(x, (str, int, float))], True
        except Exception:
            pass

    # Fallback: line-by-line split
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if lines:
        return lines, True
    return [], False


def _normalize_candidate(item: str) -> str:
    s = re.sub(r"\s+", " ", (item or "").strip())
    # Strip leading bullets / numbering like "1.", "1)", "-", "*", "•"
    s = re.sub(r"^(?:[-*•]+|\d+[.)])\s*", "", s)
    # Strip surrounding quotes / trailing commas
    s = s.rstrip(",").strip().strip('"').strip("'").strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _looks_like_junk(s: str) -> bool:
    if not s or len(s) > MAX_SUGGESTION_CHARS or len(s) < 8:
        return True
    low = s.lower()
    if low in ("{", "}", "[", "]", "null", "none", "json"):
        return True
    # Drop clearly non-question preamble lines
    if not s.endswith("?") and (low.startswith("here are") or low.startswith("sure") or low.startswith("note:")):
        return True
    if not s.endswith("?") and len(s.split()) < 4:
        return True
    return False


def parse_and_normalize_suggestions(
    raw_text: str,
    last_user_question: str,
    count: int,
) -> Tuple[List[str], bool]:
    """Parse, clean, deduplicate, and filter follow-up suggestions. Returns (items, parse_ok)."""
    raw_items, parsed_any = _extract_raw_candidates(raw_text)
    if not parsed_any:
        return [], False

    q_norm = re.sub(r"\s+", " ", (last_user_question or "").strip().lower())
    out: List[str] = []
    seen: set[str] = set()

    for raw in raw_items:
        item = _normalize_candidate(raw)
        if _looks_like_junk(item):
            continue
        key = item.lower()
        if key in seen:
            continue
        if q_norm:
            sim = difflib.SequenceMatcher(None, key, q_norm).ratio()
            if sim > 0.85:
                continue
        seen.add(key)
        out.append(item)
        if len(out) >= count:
            break

    return out, len(out) > 0


def build_template_fallback(paper_titles: List[str], count: int = 2) -> List[str]:
    """Cheap deterministic fallback questions built from cited paper titles (max 2)."""
    if not paper_titles or count <= 0:
        return []
    title = paper_titles[0]
    candidates = [
        f"What are the main limitations of {title}?",
        f"How does {title} compare to its baselines?",
    ]
    return candidates[: min(2, count)]


def _error_payload(err: ChatError) -> Dict[str, str]:
    return {"code": err.code.value if hasattr(err.code, "value") else str(err.code), "message": err.message}


async def generate_suggestions(
    *,
    message_id: int,
    answer_content: str,
    answer_mode: Optional[str],
    citations: Any,
    last_user_question: str,
    count: int,
    provider_id: str,
    model_name: Optional[str],
    provider: Any,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Generate best-effort follow-up suggestions with cache, single-flight, rate guard, and fallback."""
    global _LAST_LLM_CALL_TS

    if should_skip_suggestions(answer_content, answer_mode):
        return {"suggestions": [], "source": "fallback", "error": None}

    paper_titles = extract_cited_paper_titles(citations, limit=MAX_CITED_TITLES)
    c_hash = _content_hash(answer_content)
    cache_key = (message_id, count, c_hash)

    # Fast cache check
    cached = _cache_get(cache_key)
    if cached is not None:
        return {"suggestions": cached, "source": "cache", "error": None}

    lock = _acquire_message_lock_entry(message_id)
    try:
        async with lock:
            # Re-check cache after acquiring single-flight lock
            cached = _cache_get(cache_key)
            if cached is not None:
                return {"suggestions": cached, "source": "cache", "error": None}

            messages = build_suggestion_prompt(
                last_user_question=last_user_question,
                answer_text=answer_content,
                paper_titles=paper_titles,
                count=count,
            )

            # Token budgeting before consuming the global rate-limit slot
            window = get_context_window(provider_id, model_name)
            try:
                budgeted_messages, _report = fit_messages(messages, window=window, reserve_output=256)
            except ChatError as budget_err:
                return {
                    "suggestions": build_template_fallback(paper_titles, count),
                    "source": "fallback",
                    "error": _error_payload(budget_err),
                }

            # Global rate guard: at most 1 LLM call per 2 seconds
            rate_lock = _get_rate_lock()
            async with rate_lock:
                now_mono = time.monotonic()
                if _LAST_LLM_CALL_TS > 0 and (now_mono - _LAST_LLM_CALL_TS) < SUGGESTION_RATE_INTERVAL_SECONDS:
                    return {
                        "suggestions": build_template_fallback(paper_titles, count),
                        "source": "fallback",
                        "error": {
                            "code": ChatErrorCode.rate_limited.value,
                            "message": "Suggestions rate limited. Please wait a moment.",
                        },
                    }
                _LAST_LLM_CALL_TS = now_mono

            eff_timeout = SUGGESTION_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
            try:
                raw = await asyncio.wait_for(
                    provider.complete(
                        budgeted_messages,
                        model=model_name or None,
                        temperature=0.7,
                        max_tokens=200,
                    ),
                    timeout=eff_timeout,
                )
            except Exception as exc:
                chat_err = classify_provider_exception(exc, provider_id)
                logger.debug("[ChatSuggestions] Provider call failed for msg=%s: %s", message_id, chat_err.code)
                return {
                    "suggestions": build_template_fallback(paper_titles, count),
                    "source": "fallback",
                    "error": _error_payload(chat_err),
                }

            suggestions, parse_ok = parse_and_normalize_suggestions(
                raw_text=str(raw or ""),
                last_user_question=last_user_question,
                count=count,
            )
            if not parse_ok or not suggestions:
                return {
                    "suggestions": build_template_fallback(paper_titles, count),
                    "source": "fallback",
                    "error": {
                        "code": ChatErrorCode.provider_error.value,
                        "message": "Could not parse follow-up suggestions from provider response.",
                    },
                }

            _cache_set(cache_key, suggestions)
            return {"suggestions": suggestions, "source": "llm", "error": None}
    finally:
        _release_message_lock_entry(message_id, lock)
