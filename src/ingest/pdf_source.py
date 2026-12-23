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
    if last_error is not None and (last_error.retryable or last_error.code in ("paywalled", "too_large", "not_a_pdf")):
        raise last_error

    raise IngestError("no_pdf_available", "No downloadable PDF available for this paper.", retryable=False)
