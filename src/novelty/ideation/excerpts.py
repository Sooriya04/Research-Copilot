"""
src/novelty/ideation/excerpts.py
File use: Deterministic extraction of verbatim author Limitations, Future Work, and Conclusion
excerpts directly from stored `chunks`, bypassing lossy BM25 `paper_analyses` retrieval.
- Resolves all aliases/IDs for a paper (OpenAlex, arXiv, DOI, canonical).
- Matches in strict order: section label -> heading line -> inline paragraph heading -> author phrases.
- Reads across chunk/page boundaries until the next heading, ignoring References and TOCs.
- Deduplicates chunk overlaps, preserves verbatim wording, and caps at ~800 tokens by sentence boundary.
"""

from dataclasses import dataclass
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.chat.budget import count_tokens
from src.core.logger import logger
from src.core.models import LibraryPaperModel, PaperAliasModel, PaperChunkModel
from src.papers.identity import resolve_paper

EXCERPT_KINDS: Tuple[str, ...] = ("limitations", "future_work", "conclusion")
DEFAULT_MAX_EXCERPT_TOKENS = 800

_TOC_SECTION_RE = re.compile(r"\b(?:table\s+of\s+contents|contents)\b", re.IGNORECASE)
_REF_SECTION_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s+|appendix\s+[a-z]\.?\s+)?(?:references|bibliography)\b",
    re.IGNORECASE,
)
_DOTTED_LEADER_RE = re.compile(r"\.{4,}|(?:\.\s){4,}")
_TOC_PAGE_NUM_LINE_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)*\s+|§\s*\d+(?:\.\d+)*\s+).+\s+\d{1,3}\s*$")

_SECTION_LABEL_PATTERNS: Dict[str, re.Pattern[str]] = {
    "limitations": re.compile(
        r"\b(?:limitations?|shortcomings?|caveats?|weaknesses?|threats?\s+to\s+validity)\b",
        re.IGNORECASE,
    ),
    "future_work": re.compile(
        r"\b(?:future\s+work|future\s+directions?|open\s+questions?|open\s+problems?)\b",
        re.IGNORECASE,
    ),
    "conclusion": re.compile(r"\b(?:conclusions?|concluding\s+remarks?)\b", re.IGNORECASE),
}

# Numbered / markdown / table-cell / plain standalone heading lines
_HEADING_LINE_PATTERNS: Dict[str, re.Pattern[str]] = {
    "limitations": re.compile(
        r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s+)?(?:limitations?|shortcomings?|caveats?|weaknesses?|threats?\s+to\s+validity)"
        r"(?:\s+and\s+(?:future\s+work|future\s+directions?|discussion|conclusions?))?\s*[:.]?\s*$",
        re.IGNORECASE,
    ),
    "future_work": re.compile(
        r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s+)?(?:future\s+work|future\s+directions?|open\s+questions?|open\s+problems?)\s*[:.]?\s*$",
        re.IGNORECASE,
    ),
    "conclusion": re.compile(
        r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s+)?(?:conclusions?(?:\s+and\s+(?:limitations?|future\s+work|discussion))?|concluding\s+remarks?)\s*[:.]?\s*$",
        re.IGNORECASE,
    ),
}

_TABLE_HEADING_RE = re.compile(
    r"^\|\s*(?:\d+(?:\.\d+)*\.?\s*\|\s*)?"
    r"(limitations?|shortcomings?|caveats?|threats?\s+to\s+validity|"
    r"future\s+work|future\s+directions?|open\s+questions?|"
    r"conclusions?(?:\s+and\s+(?:limitations?|future\s+work))?)\s*\|",
    re.IGNORECASE,
)

# Inline paragraph headings (e.g. "Limitations. We...", "Limitations Although...")
_INLINE_HEADING_PATTERNS: Dict[str, re.Pattern[str]] = {
    "limitations": re.compile(
        r"(?:^|\n)\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:Limitations?|Shortcomings?|Caveats?|Weaknesses?|Threats?\s+to\s+Validity)\s*(?:[:.\-—]\s+|(?=[A-Z][a-z]))"
    ),
    "future_work": re.compile(
        r"(?:^|\n)\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:Future\s+Work|Future\s+Directions?|Open\s+Questions?|Open\s+Problems?)\s*(?:[:.\-—]\s+|(?=[A-Z][a-z]))"
    ),
    "conclusion": re.compile(
        r"(?:^|\n)\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:Conclusions?|Concluding\s+Remarks?)\s*(?:[:.\-—]\s+|(?=[A-Z][a-z]))"
    ),
}

_AUTHOR_PHRASE_PATTERNS: Dict[str, re.Pattern[str]] = {
    "limitations": re.compile(
        r"\b(?:this\s+paper\s+does\s+not\s+(?:extend|cover|explore|address|evaluate)|"
        r"(?:a|another|one|main|key)\s+limitation\s+(?:of\s+(?:our|this)\s+work\s+)?is\s+that|"
        r"we\s+acknowledge\s+(?:several|the\s+following)?\s*limitations?)\b",
        re.IGNORECASE,
    ),
    "future_work": re.compile(
        r"\b(?:we\s+leave\s+.{3,90}?\s+(?:to|for)\s+(?:the\s+)?future(?:\s+work)?|"
        r"future\s+(?:work|directions?|research)\s+(?:could|should|will|includes?)|"
        r"promising\s+direction\s+for\s+future\s+work)\b",
        re.IGNORECASE,
    ),
    "conclusion": re.compile(
        r"\b(?:in\s+conclusion,?\s+we\s+(?:have\s+)?(?:proposed|presented|demonstrated|introduced)|"
        r"to\s+conclude,?\s+we\s+(?:have\s+)?(?:proposed|presented|demonstrated))\b",
        re.IGNORECASE,
    ),
}

# Stop reading when we hit another major heading (standalone or inline)
_STOP_HEADING_LINE_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:references|bibliography|acknowledg?ements?|ethical\s+considerations?|ethics\s+statement|"
    r"author\s+contributions?|broader\s+impact|impact\s+statement|appendix(?:\s+[a-z0-9]+)?|"
    r"limitations?|shortcomings?|caveats?|weaknesses?|threats?\s+to\s+validity|"
    r"future\s+work|future\s+directions?|open\s+questions?|conclusions?|discussion|related\s+work)\s*[:.]?\s*$",
    re.IGNORECASE,
)
_STOP_INLINE_RE = re.compile(
    r"(?:^|\n|\.\s+)(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(?:References|Bibliography|Acknowledg?ements?|Ethical\s+Considerations?|Ethics\s+Statement|"
    r"Author\s+Contributions?|Broader\s+Impact|Impact\s+Statement|Appendix(?:\s+[A-Z0-9]+)?|"
    r"ACL\s+\d{4}\s+Responsible\s+NLP\s+Checklist)\s*(?:[:.\-—]\s+|(?=[A-Z][a-z])|\s+A\s+For)"
)
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass
class ChunkRow:
    paper_id: str
    page_number: int
    chunk_index: int
    section: str
    content: str


def _is_toc_or_ref_chunk(ch: ChunkRow) -> bool:
    sec = (ch.section or "").strip()
    if sec and (_TOC_SECTION_RE.search(sec) or _REF_SECTION_RE.match(sec)):
        return True
    lines = [ln.strip() for ln in (ch.content or "").splitlines() if ln.strip()]
    if not lines:
        return True
    dotted = sum(1 for ln in lines if _DOTTED_LEADER_RE.search(ln))
    toc_nums = sum(1 for ln in lines if _TOC_PAGE_NUM_LINE_RE.match(ln))
    if dotted >= 3 or toc_nums >= 4:
        return True
    return False


def _stitch_chunks(parts: List[str]) -> str:
    """Concatenate chunk texts while removing suffix-prefix overlap duplicates."""
    if not parts:
        return ""
    out = parts[0].strip()
    for nxt in parts[1:]:
        nxt_s = nxt.strip()
        if not nxt_s:
            continue
        max_ov = min(len(out), len(nxt_s), 300)
        ov_len = 0
        for k in range(max_ov, 19, -1):
            if out[-k:] == nxt_s[:k]:
                ov_len = k
                break
        if ov_len > 0:
            out = out + nxt_s[ov_len:]
        else:
            out = out + "\n" + nxt_s
    return out.strip()


def _trim_to_sentence_budget(text: str, max_tokens: int) -> str:
    """Trim text at a sentence boundary so count_tokens(text) <= max_tokens."""
    clean = (text or "").strip()
    if not clean or max_tokens <= 0:
        return ""
    if count_tokens(clean) <= max_tokens:
        return clean
    sents = _SENTENCE_END_RE.split(clean)
    kept: List[str] = []
    for s in sents:
        cand = " ".join(kept + [s]).strip()
        if count_tokens(cand) <= max_tokens:
            kept.append(s)
        else:
            break
    if kept:
        return " ".join(kept).strip()
    # Single very long sentence: clip by words to fit budget
    words = clean.split()
    lo, hi = 0, len(words)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = " ".join(words[:mid]).strip()
        if count_tokens(cand) <= max_tokens:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _clean_extracted_text(text: str) -> str:
    """Normalize table-wrapped prose and strip leaked standalone/trailing page numbers."""
    if not text:
        return ""
    cleaned_lines: List[str] = []
    for raw_ln in text.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        # Strip standalone page numbers (e.g., "7067" or "18")
        if re.fullmatch(r"\d{1,5}", s):
            continue
        if s.startswith("|") and s.endswith("|"):
            # Skip markdown separator rows like | :--- | :--- |
            if set(s) <= set("|-: "):
                continue
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
            # Deduplicate repeated two-column PDF table cells
            uniq_cells: List[str] = []
            for c in cells:
                if not uniq_cells or uniq_cells[-1] != c:
                    uniq_cells.append(c)
            if uniq_cells:
                cleaned_lines.append(" ".join(uniq_cells))
        else:
            cleaned_lines.append(s)

    joined = " ".join(cleaned_lines)
    joined = re.sub(r"\s*\|\s*", " ", joined)
    joined = re.sub(r"\s+", " ", joined).strip()
    # Strip trailing page numbers after sentence-ending punctuation (e.g., "...datasets. 7067")
    joined = re.sub(r"(?<=[.!?])\s+\d{1,5}\s*$", "", joined).strip()
    return joined


def _find_line_heading(content: str, kind: str) -> Optional[int]:
    """Return char offset of body start if `kind` appears as a heading line or table heading."""
    pat = _HEADING_LINE_PATTERNS[kind]
    pos = 0
    for line in (content or "").splitlines(keepends=True):
        stripped = line.strip()
        if pat.match(stripped):
            return pos + len(line)
        tm = _TABLE_HEADING_RE.match(stripped)
        if tm and _SECTION_LABEL_PATTERNS[kind].search(tm.group(1)):
            return pos + len(line)
        pos += len(line)
    return None


def _find_inline_heading(content: str, kind: str) -> Optional[int]:
    m = _INLINE_HEADING_PATTERNS[kind].search(content or "")
    if not m:
        return None
    # Start right at the matched heading word so quote verification sees the heading/body verbatim
    start = m.start()
    while start < len(content) and content[start] in "\n\r\t ":
        start += 1
    return start


def _find_author_phrase(content: str, kind: str) -> Optional[int]:
    m = _AUTHOR_PHRASE_PATTERNS[kind].search(content or "")
    if not m:
        return None
    # Back up to start of sentence containing the phrase
    before = content[: m.start()]
    last_dot = max(before.rfind(". "), before.rfind(".\n"), before.rfind("\n"))
    return (last_dot + 1) if last_dot >= 0 else 0


def _clip_at_next_heading(text: str, skip_first_chars: int = 0) -> Tuple[str, bool]:
    """Clip `text` at the first subsequent stop heading. Returns (clipped_text, hit_stop)."""
    if not text:
        return "", False
    # 1. Line-based headings (after the opening line)
    lines = text.splitlines(keepends=True)
    pos = 0
    for idx, ln in enumerate(lines):
        if idx > 0 and pos >= skip_first_chars and _STOP_HEADING_LINE_RE.match(ln.strip()):
            return text[:pos].strip(), True
        pos += len(ln)

    # 2. Inline stop headings (e.g. "Acknowledgement ...", "Ethical Considerations ...")
    search_from = min(len(text), max(0, skip_first_chars))
    m = _STOP_INLINE_RE.search(text, pos=search_from)
    if m:
        cut = m.start()
        if text[cut:cut + 1] == ".":
            cut += 1
        return text[:cut].strip(), True

    return text.strip(), False


def _read_from_match(
    chunks: Sequence[ChunkRow],
    start_idx: int,
    start_offset: int,
    *,
    match_tier: int,
    kind: str,
) -> Tuple[str, int, int]:
    """Read verbatim text across chunk/page boundaries until the next heading."""
    origin_sec = (chunks[start_idx].section or "").strip()
    parts: List[str] = []
    first_chunk_text = (chunks[start_idx].content or "")[start_offset:]
    clipped, hit_stop = _clip_at_next_heading(first_chunk_text, skip_first_chars=25)
    if clipped:
        parts.append(clipped)
    if hit_stop:
        return _stitch_chunks(parts), chunks[start_idx].page_number, chunks[start_idx].chunk_index

    for j in range(start_idx + 1, min(len(chunks), start_idx + 5)):
        ch = chunks[j]
        if _is_toc_or_ref_chunk(ch):
            break
        cur_sec = (ch.section or "").strip()
        if match_tier == 1 and origin_sec and cur_sec and cur_sec != origin_sec:
            # Stop if section label changed and doesn't still match the target kind
            if not _SECTION_LABEL_PATTERNS[kind].search(cur_sec):
                break
        if _find_line_heading(ch.content, kind) is not None and j > start_idx:
            break
        body, stopped = _clip_at_next_heading(ch.content or "", skip_first_chars=0)
        if body:
            parts.append(body)
        if stopped:
            break

    return _stitch_chunks(parts), chunks[start_idx].page_number, chunks[start_idx].chunk_index


def extract_excerpts_from_chunks(
    chunks: Sequence[ChunkRow],
    *,
    max_tokens: int = DEFAULT_MAX_EXCERPT_TOKENS,
) -> List[Dict[str, Any]]:
    """
    Pure/sync extractor operating on ordered ChunkRow records.
    Returns list of {kind, page, chunk_index, text, matched_by, token_count}.
    """
    if not chunks:
        return []

    filtered = [ch for ch in chunks if not _is_toc_or_ref_chunk(ch)]
    if not filtered:
        return []

    # Map chunk_index -> position in full `chunks` so _read_from_match stops at References/TOC boundaries
    full_pos_by_idx = {ch.chunk_index: pos for pos, ch in enumerate(chunks)}

    raw_matches: List[Dict[str, Any]] = []
    seen_spans: set[Tuple[int, int]] = set()

    for kind in EXCERPT_KINDS:
        found: Optional[Tuple[int, int, int, str]] = None  # (idx, offset, tier, method_name)

        # Tier 1: section label
        sec_pat = _SECTION_LABEL_PATTERNS[kind]
        for idx, ch in enumerate(filtered):
            if ch.section and sec_pat.search(ch.section):
                found = (idx, 0, 1, "section_label")
                break

        # Tier 2: heading line (numbered, standalone, markdown, or table header)
        if found is None:
            for idx, ch in enumerate(filtered):
                off = _find_line_heading(ch.content, kind)
                if off is not None:
                    found = (idx, off, 2, "heading_line")
                    break

        # Tier 3: inline paragraph heading
        if found is None:
            for idx, ch in enumerate(filtered):
                off = _find_inline_heading(ch.content, kind)
                if off is not None:
                    found = (idx, off, 3, "inline_heading")
                    break

        # Tier 4: author phrases
        if found is None:
            for idx, ch in enumerate(filtered):
                off = _find_author_phrase(ch.content, kind)
                if off is not None:
                    found = (idx, off, 4, "author_phrase")
                    break

        if found is None:
            continue

        idx, off, tier, method = found
        # Avoid emitting duplicate identical text when a combined heading matches multiple kinds
        span_key = (filtered[idx].chunk_index, off)
        if span_key in seen_spans:
            continue

        text, page, chunk_idx = _read_from_match(
            chunks, full_pos_by_idx[filtered[idx].chunk_index], off, match_tier=tier, kind=kind
        )
        text = _clean_extracted_text(text)
        if not text or len(text.split()) < 6:
            continue

        # Deduplicate across kinds (e.g., if conclusion duplicates future_work)
        norm_new = re.sub(r"\s+", " ", text.lower()).strip()
        is_dup = False
        for prev in raw_matches:
            norm_prev = re.sub(r"\s+", " ", prev["text"].lower()).strip()
            if norm_new == norm_prev or norm_new in norm_prev:
                is_dup = True
                break
            if norm_prev in norm_new:
                # Strip the already-captured earlier excerpt from the broader one (e.g., future_work inside conclusion)
                idx_sub = norm_new.find(norm_prev)
                if idx_sub > 20:
                    text = text[:idx_sub].strip()
                else:
                    is_dup = True
                    break
        if is_dup or not text or len(text.split()) < 6:
            continue

        seen_spans.add(span_key)
        raw_matches.append({
            "kind": kind,
            "page": page,
            "chunk_index": chunk_idx,
            "text": text,
            "matched_by": method,
        })

    # Enforce per-paper token budget in priority order: limitations -> future_work -> conclusion
    budget_left = max(0, int(max_tokens))
    out: List[Dict[str, Any]] = []
    for item in raw_matches:
        if budget_left < 20:
            break
        trimmed = _trim_to_sentence_budget(item["text"], budget_left)
        if not trimmed:
            continue
        toks = count_tokens(trimmed)
        budget_left = max(0, budget_left - toks)
        out.append({
            "kind": item["kind"],
            "page": item["page"],
            "chunk_index": item["chunk_index"],
            "text": trimmed,
            "matched_by": item["matched_by"],
            "token_count": toks,
        })
    return out


async def _resolve_candidate_paper_ids(db: AsyncSession, paper_id: str) -> List[str]:
    """Collect every known ID/alias for `paper_id` so chunks stored under any ID are found."""
    ids: List[str] = []
    seen: set[str] = set()

    def _add(val: Optional[str]) -> None:
        s = (val or "").strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)

    _add(paper_id)

    try:
        resolved = await resolve_paper(db, paper_id)
        if resolved is not None:
            _add(resolved.canonical_id)
            _add(resolved.requested_id)
            _add(resolved.arxiv_id)
            _add(resolved.doi)
            _add(resolved.openalex_id)
    except Exception as exc:
        logger.debug("[Excerpts] resolve_paper skipped for '%s': %s", paper_id, exc)

    try:
        alias_rows = (
            await db.execute(
                select(PaperAliasModel.paper_id, PaperAliasModel.alias_value).where(
                    or_(
                        PaperAliasModel.paper_id.in_(ids),
                        PaperAliasModel.alias_value.in_(ids),
                    )
                )
            )
        ).all()
        for pid_val, aval in alias_rows:
            _add(pid_val)
            _add(aval)
    except Exception as exc:
        logger.debug("[Excerpts] alias lookup skipped for '%s': %s", paper_id, exc)

    try:
        lib_rows = (
            await db.execute(
                select(LibraryPaperModel.id, LibraryPaperModel.arxiv_id, LibraryPaperModel.doi).where(
                    or_(
                        LibraryPaperModel.id.in_(ids),
                        LibraryPaperModel.arxiv_id.in_(ids),
                        LibraryPaperModel.doi.in_(ids),
                    )
                )
            )
        ).all()
        for lid, larx, ldoi in lib_rows:
            _add(lid)
            _add(larx)
            _add(ldoi)
    except Exception as exc:
        logger.debug("[Excerpts] library lookup skipped for '%s': %s", paper_id, exc)

    return ids


async def get_author_excerpts(
    paper_id: str,
    *,
    db: Optional[AsyncSession] = None,
    max_tokens: int = DEFAULT_MAX_EXCERPT_TOKENS,
) -> List[Dict[str, Any]]:
    """
    Fetch verbatim Limitations, Future Work, and Conclusion excerpts for `paper_id`.
    Returns list of {kind, page, chunk_index, text}. Never invents text.
    """
    if db is None:
        logger.info("[Excerpts] paper=%s skipped (no db session provided)", paper_id)
        return []

    candidate_ids = await _resolve_candidate_paper_ids(db, paper_id)
    rows = (
        await db.execute(
            select(PaperChunkModel)
            .where(PaperChunkModel.paper_id.in_(candidate_ids))
            .order_by(PaperChunkModel.page_number.asc(), PaperChunkModel.chunk_index.asc())
        )
    ).scalars().all()

    if not rows:
        logger.info("[Excerpts] paper=%s no chunks found (checked ids=%s)", paper_id, candidate_ids)
        return []

    # If multiple paper_id keys had chunks, keep the one with the most chunks to avoid duplicates
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r.paper_id] = counts.get(r.paper_id, 0) + 1
    primary_pid = max(counts, key=lambda k: counts[k])

    chunk_rows = [
        ChunkRow(
            paper_id=r.paper_id,
            page_number=int(r.page_number or 1),
            chunk_index=int(r.chunk_index or 0),
            section=(r.section or "").strip(),
            content=r.content or "",
        )
        for r in rows
        if r.paper_id == primary_pid
    ]

    extracted = extract_excerpts_from_chunks(chunk_rows, max_tokens=max_tokens)
    if not extracted:
        logger.info(
            "[Excerpts] paper=%s (%s) matched 0 excerpts across %d chunks",
            paper_id,
            primary_pid,
            len(chunk_rows),
        )
        return []

    logger.info(
        "[Excerpts] paper=%s (%s) extracted %d excerpt(s): %s",
        paper_id,
        primary_pid,
        len(extracted),
        ", ".join(f"{e['kind']}(p.{e['page']},{e['matched_by']},{e['token_count']}tok)" for e in extracted),
    )
    return [
        {
            "kind": e["kind"],
            "page": e["page"],
            "chunk_index": e["chunk_index"],
            "text": e["text"],
        }
        for e in extracted
    ]
