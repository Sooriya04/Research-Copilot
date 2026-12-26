"""
src/analysis/service.py
File use: Per-paper structured extraction pipeline for Paper Analysis (SSE + SQLite persistence).
- Per-provider FIFO concurrency limiter (_ProviderLimiter) counting LLM calls with queue_ms tracking and 429 slot release.
- Timing instrumentation logging one info line per call (no paper text) and returning aggregate `timings` in SSE `done`.
- Extraction modes: auto (default) | single | grouped | per_field with token-budgeted union evidence.
- Streaming incremental JSON parsing via IncrementalFieldReader for progressive `field` events and immediate DB persistence.
- Failure handling: partial-stream missing-field per-field retry (once), transient retry (2s) + per-field fallback, fatal bad_key/unavailable abort, clean cancel.
"""

import asyncio
from collections import OrderedDict, deque
import json
import os
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.analysis.constants import (
    ANALYSIS_GROUPS,
    ANALYSIS_SYSTEM_PROMPT,
    ANALYSIS_VERSION,
    BATCH_FIELD_ORDER,
    BATCH_MAX_OUTPUT_TOKENS,
    BATCH_OUTPUT_RESERVE_TOKENS,
    BATCH_SINGLE_MIN_WINDOW,
    BATCH_SYSTEM_PROMPT,
    FIELD_INSTRUCTIONS,
    FIELD_KEYS,
    FIELD_SECTION_PREFS,
    FIELD_TITLES,
    MAX_BATCH_DETAIL_WORDS,
    MAX_BATCH_SUMMARY_WORDS,
    MAX_EVIDENCE_CHUNKS,
    MAX_ERROR_CHARS,
    MAX_GROUP_EVIDENCE_CHUNKS,
    MAX_SINGLE_EVIDENCE_CHUNKS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_WORDS,
    VALID_ANALYSIS_MODES,
    compute_source_fingerprint,
    field_query_text,
)
from src.analysis.stream_json import IncrementalFieldReader
from src.chat.budget import count_tokens, fit_messages, get_context_window
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.chat.suggestions import strip_code_fences
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperAnalysisModel, PaperChunkModel, utcnow
from src.providers.base import ChatMessage, Usage

_PROVIDER_LIMITERS: Dict[str, "_ProviderLimiter"] = {}
_ACTIVE_PAPER_LOCK_SET: set[str] = set()
_ABSTRACT_INGEST_COOLDOWN: "OrderedDict[str, float]" = OrderedDict()
_INGEST_COOLDOWN_SECONDS = 1800.0  # 30 min
_MAX_INGEST_COOLDOWN_ENTRIES = 512

_CIT_TAG_RE = re.compile(r"\[p\.(\d+)(?:\s*·\s*([^\]]+))?\]")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")

_DEFAULT_CONCURRENCY_MAP: Dict[str, int] = {
    "agy": 2,
    "antigravity": 2,
    "ollama": 1,
    "local": 1,
    "local-openai": 1,
    "vllm": 1,
    "lmstudio": 1,
    "localai": 1,
    "default": 4,
}


class _ProviderLimiter:
    """Strict FIFO async concurrency limiter that measures queue wait time in milliseconds."""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self._in_flight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    async def acquire(self) -> float:
        t_wait = time.perf_counter()
        if self._in_flight < self.limit and not self._waiters:
            self._in_flight += 1
            return 0.0
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut in self._waiters:
                self._waiters.remove(fut)
            elif not fut.cancelled():
                # Slot was handed off just as we were cancelled; pass it along.
                self.release()
            raise
        return round((time.perf_counter() - t_wait) * 1000.0, 2)

    def release(self) -> None:
        while self._waiters:
            nxt = self._waiters.popleft()
            if not nxt.done():
                nxt.set_result(None)
                return
        if self._in_flight > 0:
            self._in_flight -= 1


def get_provider_concurrency_limit(provider_id: str) -> int:
    """Resolve concurrency cap for a provider (env ANALYSIS_CONCURRENCY_<PROVIDER> > settings > defaults)."""
    p_low = (provider_id or "default").strip().lower()
    env_key = "ANALYSIS_CONCURRENCY_" + re.sub(r"[^A-Za-z0-9]+", "_", p_low).upper()
    env_val = (os.environ.get(env_key) or "").strip()
    if env_val:
        try:
            parsed = int(env_val)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    cfg_map = getattr(settings, "analysis_concurrency", None) or _DEFAULT_CONCURRENCY_MAP
    if p_low in cfg_map:
        return max(1, int(cfg_map[p_low]))
    if p_low in _DEFAULT_CONCURRENCY_MAP:
        return _DEFAULT_CONCURRENCY_MAP[p_low]
    return max(1, int(cfg_map.get("default", 4)))


def get_provider_limiter(provider_id: str) -> _ProviderLimiter:
    """Return the shared FIFO limiter for the given provider_id."""
    key = (provider_id or "default").strip().lower()
    limit = get_provider_concurrency_limit(key)
    limiter = _PROVIDER_LIMITERS.get(key)
    if limiter is None or limiter.limit != limit:
        limiter = _ProviderLimiter(limit)
        _PROVIDER_LIMITERS[key] = limiter
    return limiter


def reset_analysis_runtime_state() -> None:
    """Reset runtime locks, per-provider limiters, and ingest cooldowns (for tests)."""
    _PROVIDER_LIMITERS.clear()
    _ACTIVE_PAPER_LOCK_SET.clear()
    _ABSTRACT_INGEST_COOLDOWN.clear()


def acquire_paper_analysis_lock(canonical_id: str) -> bool:
    """Try to mark a paper as actively analyzing. Returns False if already busy."""
    if canonical_id in _ACTIVE_PAPER_LOCK_SET:
        return False
    _ACTIVE_PAPER_LOCK_SET.add(canonical_id)
    return True


def release_paper_analysis_lock(canonical_id: str) -> None:
    """Always release a paper's analysis lock."""
    _ACTIVE_PAPER_LOCK_SET.discard(canonical_id)


def is_analysis_stale(
    row: Optional[PaperAnalysisModel],
    *,
    current_fingerprint: str,
    current_evidence_level: str,
) -> bool:
    """True if stored row is older version, older fingerprint, or abstract-only when full text now exists."""
    if row is None:
        return False
    if (row.analysis_version or 0) < ANALYSIS_VERSION:
        return True
    if row.evidence_level != "full_text" and current_evidence_level == "full_text":
        return True
    if row.source_fingerprint != current_fingerprint:
        return True
    return False


def _truncate_words(text: str, max_words: int, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    words = [w for w in re.sub(r"\s+", " ", (text or "").strip()).split(" ") if w]
    if len(words) > max_words:
        clipped = " ".join(words[:max_words])[:max_chars].rstrip(".,;:")
    else:
        clipped = " ".join(words)[:max_chars]
    return clipped.strip()


def _word_count(text: str) -> int:
    return len([w for w in (text or "").split() if w])


def trim_detail_bullets(detail: str, max_words: int = MAX_BATCH_DETAIL_WORDS) -> str:
    """If detail exceeds max_words, trim at the last complete bullet (keeping citations intact)."""
    text = (detail or "").strip()
    if _word_count(text) <= max_words:
        return text

    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    bullets: List[str] = []
    for ln in lines:
        if _BULLET_LINE_RE.match(ln) or not bullets:
            bullets.append(ln)
        else:
            bullets[-1] = bullets[-1] + "\n" + ln

    kept: List[str] = []
    running = 0
    for b in bullets:
        bw = _word_count(b)
        if kept and running + bw > max_words:
            break
        kept.append(b)
        running += bw

    if kept and len(kept) < len(bullets):
        return "\n".join(kept).strip()
    if kept and running <= max_words:
        return "\n".join(kept).strip()

    # Single huge non-bullet block: trim to sentence/word boundary while preserving any trailing citation tag
    words = text.split(" ")
    if len(words) <= max_words:
        return text
    prefix = " ".join(words[:max_words]).rstrip(".,;:")
    # If we cut inside a citation bracket, drop the incomplete bracket
    if prefix.count("[") > prefix.count("]"):
        prefix = prefix[: prefix.rfind("[")].rstrip()
    return prefix


def parse_analysis_output(raw_text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Parse single-field LLM output into (summary, detail, error_code).
    Returns error_code='empty_output' if detail is empty.
    """
    cleaned = strip_code_fences(str(raw_text or ""))
    if not cleaned:
        return None, None, "empty_output"

    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = cleaned.find("{", pos)
        if idx == -1:
            break
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(obj, dict) and ("detail" in obj or "summary" in obj):
            summary_clean, detail, err = normalize_field_object(obj, max_summary_words=MAX_SUMMARY_WORDS)
            return summary_clean, detail, err
        pos = idx + 1

    # Fallback: raw text as detail, first sentence (<=35 words) as summary
    detail = cleaned.strip()
    if not detail:
        return None, None, "empty_output"
    plain = _CIT_TAG_RE.sub("", detail)
    first_sent = re.split(r"(?<=[.!?])\s+", plain.strip())[0]
    summary = _truncate_words(first_sent, MAX_SUMMARY_WORDS, MAX_SUMMARY_CHARS)
    return summary, detail, None


def normalize_field_object(
    obj: Any,
    *,
    max_summary_words: int = MAX_BATCH_SUMMARY_WORDS,
    max_detail_words: Optional[int] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate and normalize a parsed {summary, detail} dict."""
    if not isinstance(obj, dict):
        return None, None, "empty_output"
    detail = str(obj.get("detail") or "").strip()
    if not detail:
        return None, None, "empty_output"
    if max_detail_words is not None:
        detail = trim_detail_bullets(detail, max_words=max_detail_words)
    summary_raw = str(obj.get("summary") or "").strip()
    summary_clean = _CIT_TAG_RE.sub("", summary_raw)
    summary_clean = _truncate_words(summary_clean, max_summary_words, MAX_SUMMARY_CHARS)
    if not summary_clean:
        first_sent = re.split(r"(?<=[.!?])\s+", _CIT_TAG_RE.sub("", detail).strip())[0]
        summary_clean = _truncate_words(first_sent, max_summary_words, MAX_SUMMARY_CHARS)
    return summary_clean, detail, None


def validate_and_extract_citations(
    detail: str,
    evidence_chunks: List[Dict[str, Any]],
    *,
    paper_id: str,
    paper_title: str,
    evidence_level: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Drop [p.N ...] tags referencing pages not in evidence_chunks (keeping surrounding text).
    Build citations_json from valid tags found.
    """
    by_page: Dict[int, Dict[str, Any]] = {}
    for ch in evidence_chunks:
        try:
            pnum = int(ch.get("page_number") or ch.get("page") or 1)
        except (TypeError, ValueError):
            pnum = 1
        by_page.setdefault(pnum, ch)

    valid_citations: List[Dict[str, Any]] = []
    seen_pages: set[Tuple[int, str]] = set()

    def _replace(match: re.Match) -> str:
        page_num = int(match.group(1))
        section = (match.group(2) or "").strip()
        if page_num not in by_page:
            return ""
        chunk = by_page[page_num]
        sec_label = section or str(chunk.get("section") or "General")
        key = (page_num, sec_label.lower())
        if key not in seen_pages:
            seen_pages.add(key)
            excerpt = re.sub(r"\s+", " ", str(chunk.get("content") or "").strip())[:240]
            valid_citations.append({
                "paper_id": paper_id,
                "paper_title": paper_title,
                "page": page_num,
                "section": sec_label,
                "excerpt": excerpt,
                "evidence_level": str(chunk.get("evidence_level") or evidence_level),
            })
        return match.group(0)

    cleaned_detail = _CIT_TAG_RE.sub(_replace, detail or "")
    cleaned_detail = re.sub(r"[ \t]{2,}", " ", cleaned_detail).strip()
    return cleaned_detail, valid_citations


def prioritize_evidence_chunks(
    retrieved_chunks: List[Dict[str, Any]],
    field_key: str,
    abstract_text: str = "",
    max_chunks: int = MAX_EVIDENCE_CHUNKS,
) -> List[Dict[str, Any]]:
    """
    Always include the abstract as an extra first block when available,
    then prefer chunks whose section matches the field's preferred sections.
    """
    out: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()

    abs_clean = (abstract_text or "").strip()
    if abs_clean:
        out.append({
            "chunk_id": "__abstract__",
            "chunk_index": -1,
            "page_number": 1,
            "section": "Abstract",
            "content": abs_clean,
            "evidence_level": "abstract_only",
        })

    prefs = FIELD_SECTION_PREFS.get(field_key, ())

    def _pref_rank(ch: Dict[str, Any]) -> int:
        sec = str(ch.get("section") or "").lower()
        for idx, tok in enumerate(prefs):
            if tok in sec:
                return idx
        return len(prefs) + 1

    ordered = sorted(retrieved_chunks or [], key=_pref_rank)
    for ch in ordered:
        cid = str(ch.get("chunk_id") or ch.get("id") or "")
        if cid and cid in seen_ids:
            continue
        if cid:
            seen_ids.add(cid)
        out.append({
            "chunk_id": cid or f"c_{len(out)}",
            "chunk_index": int(ch.get("chunk_index")) if ch.get("chunk_index") is not None else len(out),
            "page_number": int(ch.get("page_number") or ch.get("page") or 1),
            "section": str(ch.get("section") or "General"),
            "content": str(ch.get("content") or ""),
            "evidence_level": str(ch.get("evidence_level") or "full_text"),
        })
        if len(out) >= max_chunks:
            break
    return out[:max_chunks]


def build_union_evidence(
    evidence_by_field: Dict[str, List[Dict[str, Any]]],
    fields: List[str],
    *,
    abstract_text: str = "",
    max_chunks: int = MAX_SINGLE_EVIDENCE_CHUNKS,
    has_chunks: bool = True,
    evidence_level: str = "full_text",
    paper_title: str = "",
) -> List[Dict[str, Any]]:
    """
    Union retrieved chunks across `fields`, dedupe by chunk_id, order by document order (chunk_index),
    always place abstract first, and cap at max_chunks.
    """
    if not has_chunks:
        pseudo_content = (abstract_text or "").strip() or f"Title: {paper_title}"
        return [
            {
                "chunk_id": "__abstract__",
                "chunk_index": -1,
                "page_number": 1,
                "section": "Abstract",
                "content": pseudo_content,
                "evidence_level": evidence_level,
            }
        ]

    abstract_block: Optional[Dict[str, Any]] = None
    abs_clean = (abstract_text or "").strip()
    if abs_clean:
        abstract_block = {
            "chunk_id": "__abstract__",
            "chunk_index": -1,
            "page_number": 1,
            "section": "Abstract",
            "content": abs_clean,
            "evidence_level": "abstract_only",
        }

    unique: Dict[str, Dict[str, Any]] = {}
    for fk in fields:
        for ch in evidence_by_field.get(fk, ()):
            cid = str(ch.get("chunk_id") or ch.get("id") or "")
            if cid == "__abstract__":
                if abstract_block is None:
                    abstract_block = dict(ch)
                continue
            if not cid:
                cid = f"p{ch.get('page_number', 1)}_{ch.get('chunk_index', 0)}_{len(unique)}"
            if cid not in unique:
                raw_idx = ch.get("chunk_index")
                cidx = int(raw_idx) if raw_idx is not None else 10**6 + len(unique)
                unique[cid] = {
                    "chunk_id": cid,
                    "chunk_index": cidx,
                    "page_number": int(ch.get("page_number") or ch.get("page") or 1),
                    "section": str(ch.get("section") or "General"),
                    "content": str(ch.get("content") or ""),
                    "evidence_level": str(ch.get("evidence_level") or "full_text"),
                }

    ordered = sorted(
        unique.values(),
        key=lambda c: (c["chunk_index"], c["page_number"], c["chunk_id"]),
    )
    out: List[Dict[str, Any]] = []
    if abstract_block is not None:
        out.append(abstract_block)
    remaining = max(0, max_chunks - len(out))
    out.extend(ordered[:remaining])
    return out[:max_chunks]


def _format_source_blocks(evidence_chunks: List[Dict[str, Any]]) -> str:
    source_blocks = []
    for idx, ch in enumerate(evidence_chunks, start=1):
        pnum = int(ch.get("page_number") or 1)
        sec = re.sub(r"---\s*SOURCE\b", "- - - SOURCE", str(ch.get("section") or "General"), flags=re.IGNORECASE)
        content = re.sub(r"---\s*SOURCE\b", "- - - SOURCE", str(ch.get("content") or "").strip(), flags=re.IGNORECASE)
        source_blocks.append(f"--- SOURCE {idx} ---\n[p.{pnum} · {sec}]\n{content}")
    return "\n\n".join(source_blocks)


def _canonical_batch_order(fields: List[str]) -> List[str]:
    req_set = set(fields)
    ordered = [fk for fk in BATCH_FIELD_ORDER if fk in req_set]
    for fk in fields:
        if fk not in ordered:
            ordered.append(fk)
    return ordered


def build_field_messages(
    field_key: str,
    evidence_chunks: List[Dict[str, Any]],
    *,
    paper_title: str = "",
    provider_id: str = "",
    model_name: str = "",
) -> List[ChatMessage]:
    """Build budgeted [system, user] messages with '--- SOURCE n ---' markers for fit_messages."""
    field_title = FIELD_TITLES.get(field_key, field_key)
    instruction = FIELD_INSTRUCTIONS.get(field_key, f"Extract notes for {field_title}.")
    evidence_text = _format_source_blocks(evidence_chunks)
    user_text = (
        f"Paper: {paper_title or 'Untitled Paper'}\n"
        f"Target field: {field_title} ({field_key})\n"
        f"Field instructions: {instruction}\n\n"
        f"Evidence:\n{evidence_text}"
    )
    messages = [
        ChatMessage(role="system", content=ANALYSIS_SYSTEM_PROMPT),
        ChatMessage(role="user", content=user_text),
    ]
    window = get_context_window(provider_id, model_name)
    budgeted, _report = fit_messages(messages, window=window, reserve_output=768)
    return budgeted


def build_batch_messages_unbudgeted(
    fields: List[str],
    evidence_chunks: List[Dict[str, Any]],
    *,
    paper_title: str = "",
) -> List[ChatMessage]:
    """Build unbudgeted batched [system, user] messages preserving canonical key order."""
    ordered = _canonical_batch_order(fields)
    key_list = ", ".join(ordered)
    inst_lines = [
        f"- {fk} ({FIELD_TITLES.get(fk, fk)}): {FIELD_INSTRUCTIONS.get(fk, '')}"
        for fk in ordered
    ]
    evidence_text = _format_source_blocks(evidence_chunks)
    user_text = (
        f"Paper: {paper_title or 'Untitled Paper'}\n"
        f"Return JSON object with ONLY these keys IN THIS ORDER: {key_list}\n"
        f"What to extract for each key:\n" + "\n".join(inst_lines) + "\n\n"
        f"Evidence:\n{evidence_text}"
    )
    return [
        ChatMessage(role="system", content=BATCH_SYSTEM_PROMPT),
        ChatMessage(role="user", content=user_text),
    ]


def _estimate_msgs_tokens(messages: List[ChatMessage]) -> int:
    return sum(count_tokens(m.content or "") + 4 for m in messages)


def build_batch_messages(
    fields: List[str],
    evidence_chunks: List[Dict[str, Any]],
    *,
    paper_title: str = "",
    provider_id: str = "",
    model_name: str = "",
    reserve_output: int = BATCH_OUTPUT_RESERVE_TOKENS,
) -> Tuple[List[ChatMessage], int]:
    """Build budgeted batched messages and return (messages, max_tokens_for_call)."""
    raw_msgs = build_batch_messages_unbudgeted(fields, evidence_chunks, paper_title=paper_title)
    window = get_context_window(provider_id, model_name)
    budgeted, report = fit_messages(raw_msgs, window=window, reserve_output=reserve_output)
    available = max(256, window - report["prompt_tokens_est"] - 256)
    max_tokens = min(BATCH_MAX_OUTPUT_TOKENS, available)
    return budgeted, max_tokens


def plan_extraction_batches(
    pending_fields: List[str],
    evidence_by_field: Dict[str, List[Dict[str, Any]]],
    *,
    requested_mode: Optional[str],
    provider_id: str,
    model_name: str,
    paper_title: str,
    abstract_text: str,
    has_chunks: bool,
    evidence_level: str,
) -> Tuple[str, List[Tuple[str, List[str], List[Dict[str, Any]]]]]:
    """
    Choose extraction mode and return (effective_mode, batches).
    Each batch is (batch_kind, fields_list, evidence_chunks), where batch_kind is 'batch' or 'per_field'.
    """
    mode = (requested_mode or getattr(settings, "analysis_mode", "auto") or "auto").strip().lower()
    if mode not in VALID_ANALYSIS_MODES:
        mode = "auto"

    if not pending_fields:
        return "per_field", []

    if mode == "per_field":
        return "per_field", [("per_field", [fk], evidence_by_field[fk]) for fk in pending_fields]

    if mode == "single":
        if len(pending_fields) == 1:
            fk = pending_fields[0]
            return "per_field", [("per_field", [fk], evidence_by_field[fk])]
        ev = build_union_evidence(
            evidence_by_field,
            pending_fields,
            abstract_text=abstract_text,
            max_chunks=MAX_SINGLE_EVIDENCE_CHUNKS,
            has_chunks=has_chunks,
            evidence_level=evidence_level,
            paper_title=paper_title,
        )
        return "single", [("batch", _canonical_batch_order(pending_fields), ev)]

    if mode == "grouped":
        batches: List[Tuple[str, List[str], List[Dict[str, Any]]]] = []
        pend_set = set(pending_fields)
        used: set[str] = set()
        for grp in ANALYSIS_GROUPS:
            g_fields = [fk for fk in grp if fk in pend_set]
            if not g_fields:
                continue
            used.update(g_fields)
            if len(g_fields) == 1:
                fk = g_fields[0]
                batches.append(("per_field", [fk], evidence_by_field[fk]))
            else:
                ev = build_union_evidence(
                    evidence_by_field,
                    g_fields,
                    abstract_text=abstract_text,
                    max_chunks=MAX_GROUP_EVIDENCE_CHUNKS,
                    has_chunks=has_chunks,
                    evidence_level=evidence_level,
                    paper_title=paper_title,
                )
                batches.append(("batch", g_fields, ev))
        for fk in pending_fields:
            if fk not in used:
                batches.append(("per_field", [fk], evidence_by_field[fk]))
        return "grouped", batches

    # mode == "auto"
    if len(pending_fields) == 1:
        fk = pending_fields[0]
        return "per_field", [("per_field", [fk], evidence_by_field[fk])]

    if not has_chunks:
        ev = build_union_evidence(
            evidence_by_field,
            pending_fields,
            abstract_text=abstract_text,
            max_chunks=MAX_SINGLE_EVIDENCE_CHUNKS,
            has_chunks=False,
            evidence_level=evidence_level,
            paper_title=paper_title,
        )
        return "single", [("batch", _canonical_batch_order(pending_fields), ev)]

    window = get_context_window(provider_id, model_name)
    budget_limit = window - BATCH_OUTPUT_RESERVE_TOKENS - 256

    # Check single first (for subsets: fit check without requiring 16k if tiny? Spec: window >= 16000 for full single, subset runs in one call if fits)
    is_full = len(pending_fields) >= len(FIELD_KEYS)
    single_ev = build_union_evidence(
        evidence_by_field,
        pending_fields,
        abstract_text=abstract_text,
        max_chunks=MAX_SINGLE_EVIDENCE_CHUNKS,
        has_chunks=True,
        evidence_level=evidence_level,
        paper_title=paper_title,
    )
    single_msgs = build_batch_messages_unbudgeted(pending_fields, single_ev, paper_title=paper_title)
    single_tokens = _estimate_msgs_tokens(single_msgs)

    if (not is_full or window >= BATCH_SINGLE_MIN_WINDOW) and single_tokens <= budget_limit:
        return "single", [("batch", _canonical_batch_order(pending_fields), single_ev)]

    # Else grouped; any group that doesn't fit falls back to per_field
    pend_set = set(pending_fields)
    batches = []
    used = set()
    any_batched = False
    for grp in ANALYSIS_GROUPS:
        g_fields = [fk for fk in grp if fk in pend_set]
        if not g_fields:
            continue
        used.update(g_fields)
        if len(g_fields) == 1:
            fk = g_fields[0]
            batches.append(("per_field", [fk], evidence_by_field[fk]))
            continue
        g_ev = build_union_evidence(
            evidence_by_field,
            g_fields,
            abstract_text=abstract_text,
            max_chunks=MAX_GROUP_EVIDENCE_CHUNKS,
            has_chunks=True,
            evidence_level=evidence_level,
            paper_title=paper_title,
        )
        g_msgs = build_batch_messages_unbudgeted(g_fields, g_ev, paper_title=paper_title)
        if _estimate_msgs_tokens(g_msgs) <= budget_limit:
            batches.append(("batch", g_fields, g_ev))
            any_batched = True
        else:
            for fk in g_fields:
                batches.append(("per_field", [fk], evidence_by_field[fk]))

    for fk in pending_fields:
        if fk not in used:
            batches.append(("per_field", [fk], evidence_by_field[fk]))

    return ("grouped" if any_batched else "per_field"), batches


async def _enqueue_background_ingest_if_allowed(paper_id: str, workspace_id: Optional[str]) -> None:
    """Enqueue background PDF ingestion with a 30-minute per-paper cooldown (never blocks/raises)."""
    now = time.monotonic()
    expired = [
        pid for pid, ts in _ABSTRACT_INGEST_COOLDOWN.items()
        if (now - ts) >= _INGEST_COOLDOWN_SECONDS
    ]
    for pid in expired:
        _ABSTRACT_INGEST_COOLDOWN.pop(pid, None)

    last = _ABSTRACT_INGEST_COOLDOWN.get(paper_id, 0.0)
    if last > 0 and (now - last) < _INGEST_COOLDOWN_SECONDS:
        _ABSTRACT_INGEST_COOLDOWN.move_to_end(paper_id)
        return

    _ABSTRACT_INGEST_COOLDOWN[paper_id] = now
    _ABSTRACT_INGEST_COOLDOWN.move_to_end(paper_id)
    while len(_ABSTRACT_INGEST_COOLDOWN) > _MAX_INGEST_COOLDOWN_ENTRIES:
        _ABSTRACT_INGEST_COOLDOWN.popitem(last=False)

    try:
        from src.ingest.runner import get_ingest_runner
        await get_ingest_runner().enqueue(paper_id=paper_id, workspace_id=workspace_id)
    except Exception as exc:
        logger.debug("[PaperAnalysis] Background ingest enqueue skipped for '%s': %s", paper_id, exc)


async def get_paper_chunk_fingerprint(db: AsyncSession, canonical_id: str) -> Tuple[str, str]:
    """Return (evidence_level, source_fingerprint) for a canonical paper_id."""
    rows = (
        await db.execute(
            select(PaperChunkModel.id).where(PaperChunkModel.paper_id == canonical_id)
        )
    ).all()
    if rows:
        return "full_text", compute_source_fingerprint([r[0] for r in rows], is_abstract_only=False)
    return "abstract_only", "abstract"


async def _upsert_analysis_row(
    db: AsyncSession,
    *,
    paper_id: str,
    field: str,
    status: str,
    summary: Optional[str],
    detail: Optional[str],
    citations: List[Dict[str, Any]],
    evidence_level: str,
    provider_id: str,
    model_name: str,
    error_code: Optional[str],
    error_message: Optional[str],
    source_fingerprint: str,
) -> None:
    existing = (
        await db.execute(
            select(PaperAnalysisModel).where(
                PaperAnalysisModel.paper_id == paper_id,
                PaperAnalysisModel.field == field,
            )
        )
    ).scalar_one_or_none()
    safe_summary = (summary or "")[:MAX_SUMMARY_CHARS] if summary is not None else None
    safe_err_msg = (error_message or "")[:MAX_ERROR_CHARS] if error_message is not None else None
    if existing:
        existing.status = status
        existing.summary = safe_summary
        existing.detail = detail
        existing.citations_json = citations
        existing.evidence_level = evidence_level
        existing.provider = provider_id
        existing.model = model_name
        existing.error_code = error_code
        existing.error_message = safe_err_msg
        existing.analysis_version = ANALYSIS_VERSION
        existing.source_fingerprint = source_fingerprint
        existing.updated_at = utcnow()
    else:
        db.add(
            PaperAnalysisModel(
                paper_id=paper_id,
                field=field,
                status=status,
                summary=safe_summary,
                detail=detail,
                citations_json=citations,
                evidence_level=evidence_level,
                provider=provider_id,
                model=model_name,
                error_code=error_code,
                error_message=safe_err_msg,
                analysis_version=ANALYSIS_VERSION,
                source_fingerprint=source_fingerprint,
            )
        )
    await db.commit()


def _log_call_timing(
    *,
    provider_id: str,
    model_name: str,
    mode: str,
    fields: List[str],
    evidence_chunks: int,
    prompt_tokens_est: int,
    queue_ms: float,
    ttft_ms: float,
    total_ms: float,
    output_tokens: int,
    estimated: bool,
    retries: int,
) -> Dict[str, Any]:
    logger.info(
        "[PaperAnalysis:call] provider=%s model=%s mode=%s fields=%s chunks=%d "
        "prompt_tok=%d out_tok=%d est=%s queue_ms=%.1f ttft_ms=%.1f total_ms=%.1f retries=%d",
        provider_id,
        model_name or "-",
        mode,
        ",".join(fields),
        evidence_chunks,
        prompt_tokens_est,
        output_tokens,
        str(estimated).lower(),
        queue_ms,
        ttft_ms,
        total_ms,
        retries,
    )
    return {
        "fields": list(fields),
        "queue_ms": round(queue_ms, 1),
        "ttft_ms": round(ttft_ms, 1),
        "total_ms": round(total_ms, 1),
        "output_tokens": int(output_tokens),
        "estimated": bool(estimated),
    }


def _extract_usage_tokens(usage: Any, fallback_text: str) -> Tuple[int, bool]:
    if isinstance(usage, Usage) and usage.completion_tokens is not None:
        return int(usage.completion_tokens), False
    if isinstance(usage, dict) and usage.get("completion_tokens") is not None:
        return int(usage["completion_tokens"]), False
    return count_tokens(fallback_text), True


async def _call_provider_once(
    provider: Any,
    messages: List[ChatMessage],
    model_name: Optional[str],
    *,
    max_tokens: int = 700,
) -> Tuple[str, Optional[Usage]]:
    """Invoke complete_ex (preferred) or complete with temperature=0.2 and max_tokens."""
    if hasattr(provider, "complete_ex") and callable(provider.complete_ex):
        res = await provider.complete_ex(
            messages,
            model=model_name or None,
            temperature=0.2,
            max_tokens=max_tokens,
        )
        if isinstance(res, tuple) and len(res) == 2:
            return str(res[0] or ""), res[1]
        return str(res or ""), None
    text = await provider.complete(
        messages,
        model=model_name or None,
        temperature=0.2,
        max_tokens=max_tokens,
    )
    return str(text or ""), None


def _has_real_stream_chat_ex(provider: Any) -> bool:
    """True only when provider defines an explicit stream_chat_ex (avoids auto-generated MagicMock attrs)."""
    from unittest.mock import Mock

    fn = getattr(provider, "stream_chat_ex", None)
    if fn is None or not callable(fn):
        return False
    if isinstance(provider, Mock):
        # Only use stream_chat_ex on mocks when explicitly set in __dict__ or side_effect configured
        return "stream_chat_ex" in getattr(provider, "__dict__", {}) and not isinstance(fn, Mock)
    return True


async def _stream_or_complete(
    provider: Any,
    messages: List[ChatMessage],
    model_name: Optional[str],
    *,
    max_tokens: int,
    on_text: Any,
) -> Tuple[str, Optional[Usage], float, float]:
    """
    Stream text chunks via stream_chat_ex calling on_text(chunk) for each chunk,
    falling back to complete_ex/complete if streaming is unavailable or fails before yielding.
    Returns (full_text, usage, ttft_ms, total_ms).
    """
    t0 = time.perf_counter()
    first_chunk_ms: Optional[float] = None
    chunks: List[str] = []
    usage: Optional[Usage] = None

    if _has_real_stream_chat_ex(provider):
        try:
            agen = provider.stream_chat_ex(
                messages,
                model=model_name or None,
                temperature=0.2,
                max_tokens=max_tokens,
            )
            async for item in agen:
                if isinstance(item, Usage):
                    usage = item
                    continue
                if item:
                    s = str(item)
                    if first_chunk_ms is None:
                        first_chunk_ms = (time.perf_counter() - t0) * 1000.0
                    chunks.append(s)
                    await on_text(s)
            total_ms = (time.perf_counter() - t0) * 1000.0
            ttft_ms = first_chunk_ms if first_chunk_ms is not None else total_ms
            return "".join(chunks), usage, ttft_ms, max(total_ms, ttft_ms)
        except asyncio.CancelledError:
            raise
        except (NotImplementedError, AttributeError, TypeError):
            if chunks:
                raise
            # Fall through to complete_ex
        except Exception:
            if chunks:
                raise
            # Let caller classify/retry

            raise

    raw, usage = await _call_provider_once(provider, messages, model_name, max_tokens=max_tokens)
    total_ms = (time.perf_counter() - t0) * 1000.0
    if raw:
        await on_text(raw)
    return raw, usage, total_ms, total_ms


def _make_timings_payload(
    *,
    mode: str,
    total_ms: float,
    retrieval_ms: float,
    ttft_ms_first_field: Optional[float],
    per_call: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "mode": mode,
        "llm_calls": len(per_call),
        "total_ms": round(total_ms, 1),
        "retrieval_ms": round(retrieval_ms, 1),
        "ttft_ms_first_field": round(ttft_ms_first_field, 1) if ttft_ms_first_field is not None else None,
        "per_call": per_call,
    }


def _build_field_event_payload(
    fk: str,
    obj_or_text: Any,
    ev_chunks: List[Dict[str, Any]],
    *,
    canonical_id: str,
    paper_title: str,
    evidence_level: str,
    is_batch: bool,
) -> Dict[str, Any]:
    if is_batch:
        summary, detail, parse_err = normalize_field_object(
            obj_or_text,
            max_summary_words=MAX_BATCH_SUMMARY_WORDS,
            max_detail_words=MAX_BATCH_DETAIL_WORDS,
        )
    else:
        summary, detail, parse_err = parse_analysis_output(obj_or_text)
    if parse_err or not detail:
        return {
            "key": fk,
            "status": "failed",
            "summary": None,
            "detail": None,
            "citations": [],
            "evidence_level": evidence_level,
            "error_code": parse_err or "empty_output",
            "error_message": "Provider returned empty output.",
        }
    clean_detail, citations = validate_and_extract_citations(
        detail,
        ev_chunks,
        paper_id=canonical_id,
        paper_title=paper_title,
        evidence_level=evidence_level,
    )
    return {
        "key": fk,
        "status": "done",
        "summary": summary or "",
        "detail": clean_detail,
        "citations": citations,
        "evidence_level": evidence_level,
    }


async def analyze_paper_stream(
    *,
    db: AsyncSession,
    canonical_id: str,
    paper_title: str,
    abstract_text: str,
    fields: List[str],
    force: bool,
    provider_id: str,
    model_name: str,
    provider: Any,
    retriever: Any,
    workspace_id: Optional[str] = None,
    mode: Optional[str] = None,
    rate_retry_delay_s: float = 3.0,
    transient_retry_delay_s: float = 2.0,
) -> AsyncGenerator[Tuple[str, Dict[str, Any]], None]:
    """
    Run structured extraction for `fields` and yield (event_name, payload) tuples.
    Caller must hold the per-paper lock via acquire_paper_analysis_lock(canonical_id)
    and release it in finally.
    """
    t_start = time.perf_counter()
    yield ("status", {"stage": "reading", "message": "Reading paper"})

    evidence_level, source_fp = await get_paper_chunk_fingerprint(db, canonical_id)
    has_chunks = evidence_level == "full_text"

    if not has_chunks:
        evidence_level = "abstract_only" if (abstract_text or "").strip() else "title_only"
        source_fp = "abstract"
        await _enqueue_background_ingest_if_allowed(canonical_id, workspace_id)
        yield (
            "status",
            {
                "stage": "abstract_only",
                "message": "Full text isn't indexed yet — analyzing from the abstract",
            },
        )

    existing_rows = (
        await db.execute(
            select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id == canonical_id)
        )
    ).scalars().all()
    existing_by_field = {r.field: r for r in existing_rows}

    pending_fields: List[str] = []
    fields_done = 0
    fields_failed = 0

    for fk in fields:
        row = existing_by_field.get(fk)
        if not force and row and row.status == "done" and not is_analysis_stale(
            row, current_fingerprint=source_fp, current_evidence_level=evidence_level
        ):
            fields_done += 1
            yield (
                "field",
                {
                    "key": fk,
                    "status": "done",
                    "summary": row.summary or "",
                    "detail": row.detail or "",
                    "citations": row.citations_json or [],
                    "evidence_level": row.evidence_level,
                },
            )
        else:
            pending_fields.append(fk)

    if not pending_fields:
        total_ms = (time.perf_counter() - t_start) * 1000.0
        yield (
            "done",
            {
                "status": "completed",
                "fields_done": fields_done,
                "fields_failed": 0,
                "evidence_level": evidence_level,
                "provider": provider_id,
                "model": model_name,
                "timings": _make_timings_payload(
                    mode="cached",
                    total_ms=total_ms,
                    retrieval_ms=0.0,
                    ttft_ms_first_field=None,
                    per_call=[],
                ),
            },
        )
        return

    # Pre-fetch per-field evidence on the request's db session (SQLAlchemy AsyncSession is not concurrency-safe)
    t_ret = time.perf_counter()
    evidence_by_field: Dict[str, List[Dict[str, Any]]] = {}
    for fk in pending_fields:
        if has_chunks:
            try:
                ret_chunks = await retriever.retrieve(
                    paper_id=canonical_id,
                    query=field_query_text(fk),
                    db=db,
                    top_k=MAX_EVIDENCE_CHUNKS,
                )
            except Exception as exc:
                logger.debug("[PaperAnalysis] Retrieval failed for '%s' (%s): %s", canonical_id, fk, exc)
                ret_chunks = []
            evidence_by_field[fk] = prioritize_evidence_chunks(
                list(ret_chunks or []),
                fk,
                abstract_text=abstract_text,
                max_chunks=MAX_EVIDENCE_CHUNKS,
            )
        else:
            pseudo_content = (abstract_text or "").strip() or f"Title: {paper_title}"
            evidence_by_field[fk] = [
                {
                    "chunk_id": "__abstract__",
                    "chunk_index": -1,
                    "page_number": 1,
                    "section": "Abstract",
                    "content": pseudo_content,
                    "evidence_level": evidence_level,
                }
            ]
    retrieval_ms = (time.perf_counter() - t_ret) * 1000.0

    effective_mode, batches = plan_extraction_batches(
        pending_fields,
        evidence_by_field,
        requested_mode=mode,
        provider_id=provider_id,
        model_name=model_name,
        paper_title=paper_title,
        abstract_text=abstract_text,
        has_chunks=has_chunks,
        evidence_level=evidence_level,
    )

    limiter = get_provider_limiter(provider_id)
    per_call_timings: List[Dict[str, Any]] = []
    ttft_first_field: Optional[float] = None
    abort_event = asyncio.Event()
    fatal_holder: List[ChatError] = []
    completed_any = False
    event_queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue()

    async def _emit_field(payload: Dict[str, Any]) -> None:
        await event_queue.put(("field", payload))

    async def _run_per_field_call(fk: str, ev_chunks: List[Dict[str, Any]], call_mode: str = "per_field") -> None:
        if abort_event.is_set():
            return
        try:
            messages = build_field_messages(
                fk,
                ev_chunks,
                paper_title=paper_title,
                provider_id=provider_id,
                model_name=model_name,
            )
        except ChatError as b_err:
            await _emit_field({
                "key": fk,
                "status": "failed",
                "summary": None,
                "detail": None,
                "citations": [],
                "evidence_level": evidence_level,
                "error_code": b_err.code.value,
                "error_message": b_err.message[:MAX_ERROR_CHARS],
            })
            return

        prompt_tok = _estimate_msgs_tokens(messages)
        raw = ""
        usage: Optional[Usage] = None
        last_err: Optional[ChatError] = None
        retries = 0
        total_queue_ms = 0.0
        ttft_ms = 0.0
        call_ms = 0.0

        for attempt in range(2):
            if abort_event.is_set():
                return
            should_retry = False
            q_ms = await limiter.acquire()
            total_queue_ms += q_ms
            t_call = time.perf_counter()
            try:
                if abort_event.is_set():
                    return
                raw, usage = await _call_provider_once(provider, messages, model_name, max_tokens=700)
                call_ms = (time.perf_counter() - t_call) * 1000.0
                ttft_ms = call_ms
                last_err = None
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                call_ms = (time.perf_counter() - t_call) * 1000.0
                ttft_ms = call_ms
                chat_err = classify_provider_exception(exc, provider_id)
                last_err = chat_err
                if chat_err.code == ChatErrorCode.rate_limited and attempt == 0:
                    should_retry = True
                    retries += 1
            finally:
                limiter.release()
            if should_retry:
                await asyncio.sleep(rate_retry_delay_s)
                continue
            break

        out_tok, is_est = _extract_usage_tokens(usage, raw)
        per_call_timings.append(
            _log_call_timing(
                provider_id=provider_id,
                model_name=model_name,
                mode=call_mode,
                fields=[fk],
                evidence_chunks=len(ev_chunks),
                prompt_tokens_est=prompt_tok,
                queue_ms=total_queue_ms,
                ttft_ms=ttft_ms,
                total_ms=call_ms,
                output_tokens=out_tok,
                estimated=is_est,
                retries=retries,
            )
        )

        if last_err is not None:
            if not completed_any and last_err.code in (
                ChatErrorCode.bad_key,
                ChatErrorCode.provider_unavailable,
            ):
                if not fatal_holder:
                    fatal_holder.append(last_err)
                abort_event.set()
                await event_queue.put(("fatal", last_err))
                return
            await _emit_field({
                "key": fk,
                "status": "failed",
                "summary": None,
                "detail": None,
                "citations": [],
                "evidence_level": evidence_level,
                "error_code": last_err.code.value,
                "error_message": last_err.message[:MAX_ERROR_CHARS],
            })
            return

        payload = _build_field_event_payload(
            fk,
            raw,
            ev_chunks,
            canonical_id=canonical_id,
            paper_title=paper_title,
            evidence_level=evidence_level,
            is_batch=False,
        )
        await _emit_field(payload)

    async def _run_batch_call(batch_fields: List[str], ev_chunks: List[Dict[str, Any]]) -> None:
        nonlocal ttft_first_field
        if abort_event.is_set():
            return
        try:
            messages, max_tokens = build_batch_messages(
                batch_fields,
                ev_chunks,
                paper_title=paper_title,
                provider_id=provider_id,
                model_name=model_name,
            )
        except ChatError:
            # Fall back to per-field if batch prompt can't fit
            for fk in batch_fields:
                if abort_event.is_set():
                    return
                await _run_per_field_call(fk, evidence_by_field[fk])
            return

        prompt_tok = _estimate_msgs_tokens(messages)
        expected_set = set(batch_fields)
        emitted_ok: set[str] = set()
        emitted_invalid: set[str] = set()
        raw_full = ""
        usage: Optional[Usage] = None
        last_err: Optional[ChatError] = None
        retries = 0
        total_queue_ms = 0.0
        ttft_ms = 0.0
        call_ms = 0.0

        for attempt in range(2):
            if abort_event.is_set():
                return
            reader = IncrementalFieldReader(expected_keys=expected_set)
            should_retry_delay: Optional[float] = None
            raw_chunks_acc: List[str] = []

            q_ms = await limiter.acquire()
            total_queue_ms += q_ms
            t_call = time.perf_counter()

            async def _on_chunk(chunk_text: str) -> None:
                nonlocal ttft_first_field
                raw_chunks_acc.append(chunk_text)
                for key, val_obj in reader.feed(chunk_text):
                    if key in emitted_ok or key in emitted_invalid:
                        continue
                    payload = _build_field_event_payload(
                        key,
                        val_obj,
                        ev_chunks,
                        canonical_id=canonical_id,
                        paper_title=paper_title,
                        evidence_level=evidence_level,
                        is_batch=True,
                    )
                    if payload["status"] == "done":
                        emitted_ok.add(key)
                        if ttft_first_field is None:
                            ttft_first_field = (time.perf_counter() - t_start) * 1000.0
                        await _emit_field(payload)
                    else:
                        # Defer empty/invalid object to per-field retry once
                        emitted_invalid.add(key)

            try:
                if abort_event.is_set():
                    return
                raw_full, usage, ttft_ms, call_ms = await _stream_or_complete(
                    provider,
                    messages,
                    model_name,
                    max_tokens=max_tokens,
                    on_text=_on_chunk,
                )
                last_err = None
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                call_ms = (time.perf_counter() - t_call) * 1000.0
                if not ttft_ms:
                    ttft_ms = call_ms
                raw_full = "".join(raw_chunks_acc)
                chat_err = classify_provider_exception(exc, provider_id)
                last_err = chat_err

                # Fatal auth/unavailable on first call with nothing emitted yet
                if (
                    not completed_any
                    and not emitted_ok
                    and chat_err.code in (ChatErrorCode.bad_key, ChatErrorCode.provider_unavailable)
                ):
                    break

                # Only retry whole batch if nothing has been parsed yet
                if not emitted_ok and attempt == 0:
                    if chat_err.code == ChatErrorCode.rate_limited:
                        should_retry_delay = rate_retry_delay_s
                        retries += 1
                    elif chat_err.retryable:
                        should_retry_delay = transient_retry_delay_s
                        retries += 1
            finally:
                limiter.release()

            if should_retry_delay is not None:
                await asyncio.sleep(should_retry_delay)
                continue
            break

        out_tok, is_est = _extract_usage_tokens(usage, raw_full)
        per_call_timings.append(
            _log_call_timing(
                provider_id=provider_id,
                model_name=model_name,
                mode=effective_mode,
                fields=batch_fields,
                evidence_chunks=len(ev_chunks),
                prompt_tokens_est=prompt_tok,
                queue_ms=total_queue_ms,
                ttft_ms=ttft_ms,
                total_ms=call_ms,
                output_tokens=out_tok,
                estimated=is_est,
                retries=retries,
            )
        )

        if (
            last_err is not None
            and not completed_any
            and not emitted_ok
            and last_err.code in (ChatErrorCode.bad_key, ChatErrorCode.provider_unavailable)
        ):
            if not fatal_holder:
                fatal_holder.append(last_err)
            abort_event.set()
            await event_queue.put(("fatal", last_err))
            return

        # Re-run ONLY missing/invalid fields via per-field path (once)
        missing_fields = [fk for fk in batch_fields if fk not in emitted_ok]
        for fk in missing_fields:
            if abort_event.is_set():
                return
            await _run_per_field_call(fk, evidence_by_field[fk], call_mode="per_field")

    async def _run_all() -> None:
        tasks: List[asyncio.Task[None]] = []
        for kind, b_fields, b_ev in batches:
            if kind == "batch":
                tasks.append(asyncio.create_task(_run_batch_call(b_fields, b_ev)))
            else:
                fk = b_fields[0]
                tasks.append(asyncio.create_task(_run_per_field_call(fk, b_ev)))
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            raise
        finally:
            await event_queue.put(("__done__", None))

    runner_task = asyncio.create_task(_run_all())
    total = len(pending_fields)
    done_count = 0

    try:
        while True:
            ev_kind, payload = await event_queue.get()
            if ev_kind == "__done__":
                break
            if ev_kind == "fatal":
                runner_task.cancel()
                f_err: ChatError = payload
                yield (
                    "error",
                    {
                        "code": f_err.code.value,
                        "message": f_err.message,
                        "retryable": f_err.retryable,
                    },
                )
                total_ms = (time.perf_counter() - t_start) * 1000.0
                yield (
                    "done",
                    {
                        "status": "error",
                        "fields_done": fields_done,
                        "fields_failed": fields_failed,
                        "evidence_level": evidence_level,
                        "provider": provider_id,
                        "model": model_name,
                        "timings": _make_timings_payload(
                            mode=effective_mode,
                            total_ms=total_ms,
                            retrieval_ms=retrieval_ms,
                            ttft_ms_first_field=ttft_first_field,
                            per_call=per_call_timings,
                        ),
                    },
                )
                return

            fk = payload["key"]
            done_count += 1
            title = FIELD_TITLES.get(fk, fk)
            if ttft_first_field is None and payload["status"] == "done":
                ttft_first_field = (time.perf_counter() - t_start) * 1000.0

            yield (
                "status",
                {
                    "stage": "analyzing",
                    "message": f"Analyzing {done_count}/{total}: {title}",
                },
            )

            await _upsert_analysis_row(
                db,
                paper_id=canonical_id,
                field=fk,
                status=payload["status"],
                summary=payload.get("summary"),
                detail=payload.get("detail"),
                citations=payload.get("citations") or [],
                evidence_level=evidence_level,
                provider_id=provider_id,
                model_name=model_name,
                error_code=payload.get("error_code"),
                error_message=payload.get("error_message"),
                source_fingerprint=source_fp,
            )

            if payload["status"] == "done":
                fields_done += 1
                completed_any = True
            else:
                fields_failed += 1

            yield ("field", payload)
    except asyncio.CancelledError:
        runner_task.cancel()
        try:
            await runner_task
        except (asyncio.CancelledError, Exception):
            pass
        raise
    finally:
        if not runner_task.done():
            runner_task.cancel()

    final_status = "completed" if fields_failed == 0 else ("partial" if fields_done > 0 else "error")
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    logger.info(
        "[PaperAnalysis] paper=%s mode=%s status=%s calls=%d done=%d failed=%d level=%s retrieval=%.1fms elapsed=%.1fms",
        canonical_id,
        effective_mode,
        final_status,
        len(per_call_timings),
        fields_done,
        fields_failed,
        evidence_level,
        retrieval_ms,
        elapsed_ms,
    )
    yield (
        "done",
        {
            "status": final_status,
            "fields_done": fields_done,
            "fields_failed": fields_failed,
            "evidence_level": evidence_level,
            "provider": provider_id,
            "model": model_name,
            "timings": _make_timings_payload(
                mode=effective_mode,
                total_ms=elapsed_ms,
                retrieval_ms=retrieval_ms,
                ttft_ms_first_field=ttft_first_field,
                per_call=per_call_timings,
            ),
        },
    )
