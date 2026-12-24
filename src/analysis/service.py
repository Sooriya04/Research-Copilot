"""
src/analysis/service.py
File use: Per-paper, per-field structured extraction pipeline for Paper Analysis (SSE + SQLite persistence).
- parse_analysis_output: Defensively parses JSON {summary, detail} (strips fences, extracts first object, raw fallback, empty_output).
- validate_and_extract_citations: Strips [p.N ...] tags for pages absent from evidence and builds citations_json.
- prioritize_evidence_chunks: Prepends abstract block and prefers field-matching sections, capped at 8 chunks.
- is_analysis_stale: True when analysis was built from abstract/older version/older fingerprint than current chunks.
- analyze_paper_stream: Shared async generator emitting status, field, error (fatal), and done events with per-request (2) & global (2) semaphores, 429 retry, fatal bad_key/unavailable abort, immediate DB persistence, and clean cancel handling.
"""

import asyncio
from collections import OrderedDict
import json
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.analysis.constants import (
    ANALYSIS_SYSTEM_PROMPT,
    ANALYSIS_VERSION,
    FIELD_INSTRUCTIONS,
    FIELD_KEYS,
    FIELD_SECTION_PREFS,
    FIELD_TITLES,
    MAX_EVIDENCE_CHUNKS,
    MAX_ERROR_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_SUMMARY_WORDS,
    compute_source_fingerprint,
    field_query_text,
)
from src.chat.budget import fit_messages, get_context_window
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.core.logger import logger
from src.core.models import PaperAnalysisModel, PaperChunkModel, utcnow
from src.providers.base import ChatMessage

_GLOBAL_ANALYSIS_SEM: Optional[asyncio.Semaphore] = None
_ACTIVE_PAPER_LOCK_SET: set[str] = set()
_ABSTRACT_INGEST_COOLDOWN: "OrderedDict[str, float]" = OrderedDict()
_INGEST_COOLDOWN_SECONDS = 1800.0  # 30 min
_MAX_INGEST_COOLDOWN_ENTRIES = 512

_CIT_TAG_RE = re.compile(r"\[p\.(\d+)(?:\s*·\s*([^\]]+))?\]")


def _get_global_semaphore() -> asyncio.Semaphore:
    global _GLOBAL_ANALYSIS_SEM
    if _GLOBAL_ANALYSIS_SEM is None:
        _GLOBAL_ANALYSIS_SEM = asyncio.Semaphore(2)
    return _GLOBAL_ANALYSIS_SEM


def reset_analysis_runtime_state() -> None:
    """Reset runtime locks, semaphore, and ingest cooldowns (for tests)."""
    global _GLOBAL_ANALYSIS_SEM
    _GLOBAL_ANALYSIS_SEM = None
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
    words = re.sub(r"\s+", " ", (text or "").strip()).split(" ")
    clipped = " ".join(w for w in words if w)[:max_chars]
    if len(words) > max_words:
        clipped = " ".join(words[:max_words])[:max_chars].rstrip(".,;:")
    return clipped.strip()


def _strip_code_fences(raw: str) -> str:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_analysis_output(raw_text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Parse LLM output into (summary, detail, error_code).
    Returns error_code='empty_output' if detail is empty.
    """
    cleaned = _strip_code_fences(str(raw_text or ""))
    if not cleaned:
        return None, None, "empty_output"

    # Scan for the first JSON object containing "detail" or "summary"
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
            detail = str(obj.get("detail") or "").strip()
            summary_raw = str(obj.get("summary") or "").strip()
            # Strip citation tags from summary (plain text, no citations)
            summary_clean = _CIT_TAG_RE.sub("", summary_raw)
            summary_clean = _truncate_words(summary_clean, MAX_SUMMARY_WORDS, MAX_SUMMARY_CHARS)
            if not detail:
                return None, None, "empty_output"
            if not summary_clean:
                first_sent = re.split(r"(?<=[.!?])\s+", _CIT_TAG_RE.sub("", detail).strip())[0]
                summary_clean = _truncate_words(first_sent, MAX_SUMMARY_WORDS, MAX_SUMMARY_CHARS)
            return summary_clean, detail, None
        pos = idx + 1

    # Fallback: raw text as detail, first sentence (<=35 words) as summary
    detail = cleaned.strip()
    if not detail:
        return None, None, "empty_output"
    plain = _CIT_TAG_RE.sub("", detail)
    first_sent = re.split(r"(?<=[.!?])\s+", plain.strip())[0]
    summary = _truncate_words(first_sent, MAX_SUMMARY_WORDS, MAX_SUMMARY_CHARS)
    return summary, detail, None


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
            return ""  # Drop unknown page tag, keep surrounding text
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
    # Clean up double spaces introduced by stripped tags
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
            "page_number": int(ch.get("page_number") or ch.get("page") or 1),
            "section": str(ch.get("section") or "General"),
            "content": str(ch.get("content") or ""),
            "evidence_level": str(ch.get("evidence_level") or "full_text"),
        })
        if len(out) >= max_chunks:
            break
    return out[:max_chunks]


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

    source_blocks = []
    for idx, ch in enumerate(evidence_chunks, start=1):
        pnum = int(ch.get("page_number") or 1)
        sec = re.sub(r"---\s*SOURCE\b", "- - - SOURCE", str(ch.get("section") or "General"), flags=re.IGNORECASE)
        content = re.sub(r"---\s*SOURCE\b", "- - - SOURCE", str(ch.get("content") or "").strip(), flags=re.IGNORECASE)
        source_blocks.append(f"--- SOURCE {idx} ---\n[p.{pnum} · {sec}]\n{content}")

    evidence_text = "\n\n".join(source_blocks)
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


async def _call_provider_once(provider: Any, messages: List[ChatMessage], model_name: Optional[str]) -> str:
    """Invoke complete_ex (preferred) or complete with temperature=0.2, max_tokens=700."""
    if hasattr(provider, "complete_ex"):
        text, _usage = await provider.complete_ex(
            messages,
            model=model_name or None,
            temperature=0.2,
            max_tokens=700,
        )
        return str(text or "")
    return str(
        await provider.complete(
            messages,
            model=model_name or None,
            temperature=0.2,
            max_tokens=700,
        )
    )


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
    rate_retry_delay_s: float = 3.0,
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

    # Load existing rows to skip already-done & non-stale fields unless force=True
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
        yield (
            "done",
            {
                "status": "completed",
                "fields_done": fields_done,
                "fields_failed": 0,
                "evidence_level": evidence_level,
                "provider": provider_id,
                "model": model_name,
            },
        )
        return

    req_sem = asyncio.Semaphore(2)
    global_sem = _get_global_semaphore()
    fatal_error: Optional[ChatError] = None
    abort_event = asyncio.Event()
    total = len(pending_fields)
    completed_any = False

    # Pre-fetch per-field evidence on the request's db session (SQLAlchemy AsyncSession is not concurrency-safe)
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
                    "page_number": 1,
                    "section": "Abstract",
                    "content": pseudo_content,
                    "evidence_level": evidence_level,
                }
            ]

    async def _run_field(idx: int, fk: str) -> Tuple[str, Dict[str, Any], Optional[ChatError]]:
        nonlocal fatal_error
        if abort_event.is_set():
            return fk, {}, None
        async with req_sem:
            if abort_event.is_set():
                return fk, {}, None
            ev_chunks = evidence_by_field[fk]
            try:
                messages = build_field_messages(
                    fk,
                    ev_chunks,
                    paper_title=paper_title,
                    provider_id=provider_id,
                    model_name=model_name,
                )
            except ChatError as b_err:
                return fk, {
                    "key": fk,
                    "status": "failed",
                    "summary": None,
                    "detail": None,
                    "citations": [],
                    "evidence_level": evidence_level,
                    "error_code": b_err.code.value,
                    "error_message": b_err.message[:MAX_ERROR_CHARS],
                }, None

            raw = ""
            last_err: Optional[ChatError] = None
            for attempt in range(2):
                if abort_event.is_set():
                    return fk, {}, None
                should_retry = False
                async with global_sem:
                    if abort_event.is_set():
                        return fk, {}, None
                    try:
                        raw = await _call_provider_once(provider, messages, model_name)
                        last_err = None
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        chat_err = classify_provider_exception(exc, provider_id)
                        last_err = chat_err
                        if chat_err.code == ChatErrorCode.rate_limited and attempt == 0:
                            should_retry = True
                if should_retry:
                    await asyncio.sleep(rate_retry_delay_s)
                    continue
                break

            if last_err is not None:
                # Fatal bad_key / provider_unavailable before any field succeeded aborts the run
                if not completed_any and last_err.code in (
                    ChatErrorCode.bad_key,
                    ChatErrorCode.provider_unavailable,
                ):
                    fatal_error = last_err
                    abort_event.set()
                    return fk, {}, last_err
                return fk, {
                    "key": fk,
                    "status": "failed",
                    "summary": None,
                    "detail": None,
                    "citations": [],
                    "evidence_level": evidence_level,
                    "error_code": last_err.code.value,
                    "error_message": last_err.message[:MAX_ERROR_CHARS],
                }, None

            summary, detail, parse_err = parse_analysis_output(raw)
            if parse_err or not detail:
                return fk, {
                    "key": fk,
                    "status": "failed",
                    "summary": None,
                    "detail": None,
                    "citations": [],
                    "evidence_level": evidence_level,
                    "error_code": parse_err or "empty_output",
                    "error_message": "Provider returned empty output.",
                }, None

            clean_detail, citations = validate_and_extract_citations(
                detail,
                ev_chunks,
                paper_id=canonical_id,
                paper_title=paper_title,
                evidence_level=evidence_level,
            )
            return fk, {
                "key": fk,
                "status": "done",
                "summary": summary or "",
                "detail": clean_detail,
                "citations": citations,
                "evidence_level": evidence_level,
            }, None

    tasks = [
        asyncio.create_task(_run_field(idx, fk))
        for idx, fk in enumerate(pending_fields, start=1)
    ]

    try:
        done_count = 0
        for coro in asyncio.as_completed(tasks):
            fk, payload, f_err = await coro
            if f_err is not None:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                yield (
                    "error",
                    {
                        "code": f_err.code.value,
                        "message": f_err.message,
                        "retryable": f_err.retryable,
                    },
                )
                yield (
                    "done",
                    {
                        "status": "error",
                        "fields_done": fields_done,
                        "fields_failed": fields_failed,
                        "evidence_level": evidence_level,
                        "provider": provider_id,
                        "model": model_name,
                    },
                )
                return

            if not payload:
                continue

            done_count += 1
            title = FIELD_TITLES.get(fk, fk)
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
        for t in tasks:
            if not t.done():
                t.cancel()
        raise

    final_status = "completed" if fields_failed == 0 else ("partial" if fields_done > 0 else "error")
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    logger.info(
        "[PaperAnalysis] paper=%s status=%s done=%d failed=%d level=%s elapsed=%.1fms",
        canonical_id, final_status, fields_done, fields_failed, evidence_level, elapsed_ms,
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
        },
    )
