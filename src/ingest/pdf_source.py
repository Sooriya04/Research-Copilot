"""
src/ingest/pdf_source.py
File use: Ordered PDF acquisition pipeline for ingestion jobs (local library file -> pdf_url -> arXiv -> AccessResolver open-access).
- AcquiredPdf: Dataclass holding PDF bytes, source label, URL used, SHA-256 hash, and cached file path.
- acquire_pdf: Checks local file on disk first, then SSRF-safe remote fetch with on-disk caching at data/pdfs/<sha256>.pdf.
"""

import asyncio
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
from typing import Awaitable, Callable, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.logger import logger
from src.core.models import LibraryPaperModel
from src.engines.access_resolver import AccessResolver
from src.ingest.safe_fetch import IngestError, safe_fetch_pdf
from src.papers.identity import ResolvedPaper, normalize_paper_id

PdfFetcher = Callable[[str], Awaitable[Tuple[bytes, str]]]

_OPEN_ACCESS_BUDGET_S = 10.0


@dataclass
class AcquiredPdf:
    data: bytes
    source: str  # "upload" | "library_file" | "pdf_url" | "arxiv" | "open_access"
    url: Optional[str]
    sha256: str
    file_path: Optional[str] = None


def _cache_pdf_to_disk(data: bytes, sha256_hex: str, pdfs_dir: Optional[Path] = None) -> str:
    target_dir = Path(pdfs_dir or getattr(settings, "pdfs_dir", Path("./data/pdfs")))
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / f"{sha256_hex}.pdf"
    if not target_path.exists():
        target_path.write_bytes(data)
    return str(target_path)


def _validate_local_pdf(data: bytes, max_bytes: int) -> None:
    if len(data) > max_bytes:
        raise IngestError(
            "too_large",
            f"PDF exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB).",
            retryable=False,
        )
    if b"%PDF" not in data[:1024]:
        raise IngestError("not_a_pdf", "Local file is not a valid PDF (missing %PDF header).", retryable=False)


_TITLE_STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "for", "to", "with", "and", "or", "by", "via", "from", "using",
})
_NON_ALNUM_WS_RE = re.compile(r"[^a-z0-9]+")


def _norm_ws(text: Optional[str]) -> str:
    return _NON_ALNUM_WS_RE.sub(" ", (text or "").lower()).strip()


def _extract_pdf_header_text(data: bytes, max_pages: int = 2) -> str:
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        return ""
    try:
        pages = []
        for idx in range(min(max_pages, len(doc))):
            pages.append(doc[idx].get_text("text") or "")
        return "\n".join(pages)
    except Exception:
        return ""
    finally:
        try:
            doc.close()
        except Exception:
            pass


def verify_pdf_matches_paper(data: bytes, resolved: ResolvedPaper) -> None:
    """
    Verify that a downloaded PDF's opening pages plausibly match the expected paper.
    Fails open on unparseable/scanned PDFs; raises IngestError('pdf_title_mismatch') on clear mismatch.
    """
    expected_norm = _norm_ws(resolved.title)
    if len(expected_norm) < 8:
        return

    raw_text = _extract_pdf_header_text(data, max_pages=2)
    norm_text = _norm_ws(raw_text)
    if len(norm_text) < 40:
        return

    # 1. Token coverage check across opening pages
    sig_tokens = [t for t in expected_norm.split() if len(t) >= 3 and t not in _TITLE_STOPWORDS]
    if sig_tokens:
        norm_tokens = set(norm_text.split())
        hits = sum(1 for t in sig_tokens if t in norm_tokens)
        if hits / len(sig_tokens) < 0.75:
            raise IngestError(
                "pdf_title_mismatch",
                f"Downloaded PDF does not match expected paper title '{resolved.title}'.",
                retryable=False,
            )

    # 2. Prefix/subtitle-extension check (e.g. "Rise of SLMs" vs "Rise of SLMs in Healthcare: A Survey")
    raw_header = raw_text[:2000]
    pattern = r"\s+".join(re.escape(tok) for tok in expected_norm.split())
    m = re.search(pattern, raw_header, flags=re.IGNORECASE)
    if m:
        after = raw_header[m.end():]
        same_line = after.split("\n", 1)[0].strip()
        extra_words = [w for w in _norm_ws(same_line).split() if len(w) >= 2]
        if len(extra_words) >= 2:
            surnames = {
                a.strip().split()[-1].lower()
                for a in (resolved.authors or [])
                if a and a.strip() and len(a.strip().split()[-1]) >= 3
            }
            header_norm_tokens = set(_norm_ws(raw_header).split())
            needed_surnames = max(1, (len(surnames) + 1) // 2) if surnames else 0
            if not surnames or len(surnames & header_norm_tokens) < needed_surnames:
                raise IngestError(
                    "pdf_title_mismatch",
                    f"Downloaded PDF title extends beyond '{resolved.title}' (likely a different paper).",
                    retryable=False,
                )
    elif sig_tokens:
        # Expected title didn't appear contiguously; check if at least 80% of tokens appear in header
        header_tokens = set(_norm_ws(raw_header).split())
        if sum(1 for t in sig_tokens if t in header_tokens) / len(sig_tokens) < 0.8:
            raise IngestError(
                "pdf_title_mismatch",
                f"Downloaded PDF opening pages do not match '{resolved.title}'.",
                retryable=False,
            )


async def _find_library_file(resolved: ResolvedPaper, db: Optional[AsyncSession]) -> Optional[Tuple[str, str]]:
    """Return (file_path, source_label) if a library_papers row for this paper has an existing file on disk."""
    if db is None:
        return None
    try:
        ids_to_check = [v for v in (resolved.canonical_id, resolved.requested_id) if v]
        row = None
        if ids_to_check:
            res = await db.execute(
                select(LibraryPaperModel).where(LibraryPaperModel.id.in_(ids_to_check)).limit(1)
            )
            row = res.scalar_one_or_none()
        if row is None and resolved.doi:
            res = await db.execute(
                select(LibraryPaperModel).where(LibraryPaperModel.doi == resolved.doi).limit(1)
            )
            row = res.scalar_one_or_none()
        if row is None and resolved.arxiv_id:
            res = await db.execute(
                select(LibraryPaperModel).where(LibraryPaperModel.arxiv_id == resolved.arxiv_id).limit(1)
            )
            row = res.scalar_one_or_none()
        if row and row.file_path and os.path.isfile(row.file_path):
            src = "upload" if str(row.origin or "").lower() == "uploaded" or str(row.id or "").startswith("upload-") else "library_file"
            return str(row.file_path), src
    except Exception as exc:
        logger.debug("[PdfSource] library_papers file lookup skipped: %s", exc)
    return None


def _build_arxiv_pdf_url(resolved: ResolvedPaper) -> Optional[str]:
    if not resolved.arxiv_id:
        return None
    id_type, clean_id = AccessResolver.detect_identifier_type(resolved.arxiv_id)
    if id_type == "arxiv" and clean_id:
        return f"https://arxiv.org/pdf/{clean_id}.pdf"
    norm = normalize_paper_id(resolved.arxiv_id)
    if norm.kind == "arxiv" and norm.value:
        return f"https://arxiv.org/pdf/{norm.value}.pdf"
    return None


async def _find_open_access_urls(
    resolved: ResolvedPaper,
    access_resolver: Optional[AccessResolver] = None,
) -> List[str]:
    """Use existing AccessResolver to discover legal open-access PDF URLs within a 10s budget."""
    identifier = resolved.doi or resolved.openalex_id
    if not identifier:
        return []
    owns_resolver = access_resolver is None
    resolver = access_resolver or AccessResolver(timeout=8.0)
    urls: List[str] = []
    try:
        access_resp = await asyncio.wait_for(
            resolver.resolve_identifier(identifier),
            timeout=_OPEN_ACCESS_BUDGET_S,
        )
        for cand in getattr(access_resp, "access_candidates", None) or []:
            cand_url = getattr(cand, "pdf_url", None) or getattr(cand, "url", None)
            if cand_url and str(cand_url).lower().startswith(("http://", "https://")):
                urls.append(str(cand_url))
        paper_obj = getattr(access_resp, "paper", None)
        if paper_obj and getattr(paper_obj, "pdf_url", None):
            p_url = str(paper_obj.pdf_url)
            if p_url not in urls:
                urls.insert(0, p_url)
    except Exception as exc:
        logger.debug("[PdfSource] AccessResolver lookup skipped for '%s': %s", identifier, exc)
    finally:
        if owns_resolver:
            try:
                await resolver.aclose()
            except Exception:
                pass
    return urls


async def acquire_pdf(
    resolved: ResolvedPaper,
    db: Optional[AsyncSession],
    *,
    fetcher: Optional[PdfFetcher] = None,
    access_resolver: Optional[AccessResolver] = None,
    pdfs_dir: Optional[Path] = None,
) -> AcquiredPdf:
    """Acquire PDF bytes following priority: library file -> pdf_url -> arXiv -> AccessResolver OA."""
    max_bytes = int(getattr(settings, "ingest_max_pdf_mb", 40)) * 1024 * 1024
    fetch_fn = fetcher or safe_fetch_pdf

    # (a) Local library / upload file on disk
    local_hit = await _find_library_file(resolved, db)
    if local_hit is not None:
        fpath, src_label = local_hit
        data = Path(fpath).read_bytes()
        _validate_local_pdf(data, max_bytes)
        sha = hashlib.sha256(data).hexdigest()
        return AcquiredPdf(data=data, source=src_label, url=None, sha256=sha, file_path=fpath)

    # Track last meaningful error if all remote candidates fail
    last_error: Optional[IngestError] = None
    attempted_urls: set[str] = set()

    async def _try_remote(url: str, source_label: str) -> Optional[AcquiredPdf]:
        nonlocal last_error
        clean = (url or "").strip()
        if not clean or clean in attempted_urls:
            return None
        attempted_urls.add(clean)
        try:
            data, final_url = await fetch_fn(clean)
            _validate_local_pdf(data, max_bytes)
            verify_pdf_matches_paper(data, resolved)
            sha = hashlib.sha256(data).hexdigest()
            cached_path = _cache_pdf_to_disk(data, sha, pdfs_dir=pdfs_dir)
            return AcquiredPdf(data=data, source=source_label, url=final_url or clean, sha256=sha, file_path=cached_path)
        except IngestError as exc:
            last_error = exc
            return None

    # (b) resolved.pdf_url
    if resolved.pdf_url:
        hit = await _try_remote(resolved.pdf_url, "pdf_url")
        if hit is not None:
            return hit

    # (c) arXiv PDF URL
    arxiv_url = _build_arxiv_pdf_url(resolved)
    if arxiv_url:
        hit = await _try_remote(arxiv_url, "arxiv")
        if hit is not None:
            return hit

    # (d) AccessResolver open-access links (10s budget)
    oa_urls = await _find_open_access_urls(resolved, access_resolver=access_resolver)
    for oa_url in oa_urls:
        hit = await _try_remote(oa_url, "open_access")
        if hit is not None:
            return hit

    # (e) If we had a meaningful remote error (e.g. paywalled / too_large / retryable download_failed), raise it
    if last_error is not None and (
        last_error.retryable or last_error.code in ("paywalled", "too_large", "not_a_pdf", "pdf_title_mismatch")
    ):
        raise last_error

    raise IngestError("no_pdf_available", "No downloadable PDF available for this paper.", retryable=False)
