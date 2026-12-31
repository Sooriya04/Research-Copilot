import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from src.core.canonical_models import PaperSummarizeRequest, PaperSummarizeResponse
from src.core.config import settings
from src.core.database import get_db
from src.core.logger import logger
from src.core.models import LibraryPaperModel, utcnow
from src.engines.canonical_resolver import CanonicalPaperResolver
from src.engines.paper_intelligence_engine import PaperIntelligenceEngine
from src.engines.pdf_extractor import PDFExtractor

router = APIRouter(prefix="/api/v1/paper", tags=["Paper Intelligence Engine"])
engine = PaperIntelligenceEngine()
pdf_extractor = PDFExtractor()
resolver = CanonicalPaperResolver()
MAX_UPLOAD_PDF_BYTES = 50 * 1024 * 1024
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024


class ImportPaperUrlRequest(BaseModel):
    identifier: str
    topic: Optional[str] = None


@router.post("/summarize", response_model=PaperSummarizeResponse)
async def summarize_paper_endpoint(req: PaperSummarizeRequest, db: AsyncSession = Depends(get_db)):
    """Extract full PDF intelligence, benchmark evidence from Papers With Code, run Gemini Flash-Lite analysis, and verify claims with SQLite caching."""
    if not req.identifier.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Identifier cannot be empty.")

    try:
        response = await engine.summarize_paper(req, db)
        return response
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Paper intelligence failure: {e}")


@router.post("/upload")
async def upload_pdf_endpoint(
    file: UploadFile = File(...),
    topic: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """Upload a research PDF file, stream-hash to data/uploads/<sha256>.pdf, and deduplicate in LibraryPaperModel."""
    filename = file.filename or ""
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only PDF files are supported.")

    uploads_dir = Path(settings.uploads_dir).resolve()
    uploads_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = uploads_dir / f".tmp-{uuid.uuid4().hex}.pdf"

    try:
        hasher = hashlib.sha256()
        total_bytes = 0
        with open(tmp_path, "wb") as out_f:
            while True:
                chunk = await file.read(UPLOAD_READ_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_PDF_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Uploaded PDF exceeds maximum allowed size of {MAX_UPLOAD_PDF_BYTES // (1024 * 1024)} MB.",
                    )
                hasher.update(chunk)
                out_f.write(chunk)

        if total_bytes < 100:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty or corrupted.")

        file_hash = hasher.hexdigest()
        final_path = (uploads_dir / f"{file_hash}.pdf").resolve()
        if final_path.exists():
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, final_path)

        title = filename.replace(".pdf", "").replace("_", " ").title()
        total_pages = 1
        abstract = ""
        full_text = []
        try:
            import pymupdf as fitz
            doc = fitz.open(str(final_path))
            try:
                total_pages = len(doc)
                meta_title = doc.metadata.get("title")
                if meta_title and len(meta_title.strip()) > 3:
                    title = meta_title.strip()
                for page in doc:
                    full_text.append(page.get_text("text"))
                if total_pages > 0:
                    p0 = full_text[0] if full_text else ""
                    if "Abstract" in p0:
                        abs_match = re.search(
                            r"Abstract[:\s\n]+([\s\S]{100,1200}?)(?=\n\s*(?:1\.?|I\.?|Introduction|Index Terms|Keywords))",
                            p0,
                            re.IGNORECASE,
                        )
                        if abs_match:
                            abstract = re.sub(r"\s+", " ", abs_match.group(1).strip())
            finally:
                doc.close()
        except Exception as doc_err:
            logger.warning("[PaperUpload] Fast metadata extraction note: %s", doc_err)

        library_paper_id = f"upload-{file_hash}"
        served_pdf_url = f"/api/v1/paper/{library_paper_id}/file"
        stored_rel_path = str(final_path)

        existing = (
            await db.execute(
                select(LibraryPaperModel)
                .where(
                    or_(
                        LibraryPaperModel.file_hash == file_hash,
                        LibraryPaperModel.id == library_paper_id,
                    )
                )
                .limit(1)
            )
        ).scalar_one_or_none()

        now = utcnow()
        if existing is not None:
            library_paper_id = existing.id
            served_pdf_url = f"/api/v1/paper/{library_paper_id}/file"
            if not existing.file_hash:
                existing.file_hash = file_hash
            if not existing.file_path:
                existing.file_path = stored_rel_path
            if not existing.pdf_url:
                existing.pdf_url = served_pdf_url
            if (existing.total_pages or 1) <= 1 and total_pages > 1:
                existing.total_pages = total_pages
            if not (existing.abstract or "").strip() and abstract:
                existing.abstract = abstract
            existing.updated_at = now
            await db.commit()
        else:
            lib_paper = LibraryPaperModel(
                id=library_paper_id,
                title=title,
                authors_json=["Uploaded File Author(s)"],
                year=2024,
                abstract=abstract,
                pdf_url=served_pdf_url,
                origin="uploaded",
                is_saved=False,
                total_pages=total_pages,
                file_hash=file_hash,
                file_path=stored_rel_path,
                created_at=now,
                updated_at=now,
            )
            db.add(lib_paper)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                existing = (
                    await db.execute(
                        select(LibraryPaperModel)
                        .where(
                            or_(
                                LibraryPaperModel.file_hash == file_hash,
                                LibraryPaperModel.id == library_paper_id,
                            )
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    library_paper_id = existing.id
                    served_pdf_url = f"/api/v1/paper/{library_paper_id}/file"

        clean_slug = re.sub(r"[^a-z0-9]+", "-", filename.lower())[:25]
        paper_id = f"upload-{clean_slug}"
        markdown_content = "\n\n".join(full_text)

        # Register aliases mapping BOTH upload-<slug> and upload-<sha256> to library_paper_id
        # and enqueue background ingestion (best-effort; never fails the upload response).
        ingest_info = {"queued": False, "state": "not_ingested"}
        try:
            from src.core.database import AsyncSessionLocal
            from src.papers.identity import register_aliases
            from src.ingest.runner import get_ingest_runner

            async with AsyncSessionLocal() as alias_db:
                await register_aliases(
                    alias_db,
                    library_paper_id,
                    {"upload_slug": paper_id, "upload_sha": library_paper_id},
                )
            queued_res = await get_ingest_runner().enqueue(
                library_paper_id,
                hint_metadata={"title": title, "abstract": abstract},
            )
            ingest_info = {
                "queued": bool(queued_res.get("queued")),
                "state": queued_res.get("state") or "queued",
            }
        except Exception as ing_err:
            logger.debug("[PaperUpload] Background ingest enqueue skipped: %s", ing_err)

        return {
            "status": "success",
            "library_paper_id": library_paper_id,
            "ingest": ingest_info,
            "paper": {
                "id": paper_id,
                "library_paper_id": library_paper_id,
                "title": title,
                "authors": ["Uploaded File Author(s)"],
                "affiliations": [],
                "year": 2024,
                "abstract": abstract,
                "total_pages": total_pages,
                "source": "Uploaded File",
                "pdf_url": served_pdf_url,
                "markdown": markdown_content,
            },
        }
    except HTTPException:
        tmp_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        logger.error("[PaperUpload] Upload failed: %s", e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"PDF upload error: {e}")


def extract_clean_arxiv_id(s: str) -> Optional[str]:
    if not s:
        return None
    raw = s.strip()
    if raw.startswith("import-"):
        raw = raw[len("import-"):]
    raw = re.sub(r"(\d{4})-(\d{4,5})", r"\1.\2", raw)
    match = re.search(r"(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[a-z]{2})?/\d{7})", raw, re.IGNORECASE)
    if match:
        return match.group(1)
    return None


@router.post("/import-url")
async def import_paper_from_url_endpoint(req: ImportPaperUrlRequest):
    """Import research paper via arXiv ID (e.g. '2310.07240'), DOI (e.g. '10.1145/...'), or direct PDF URL for native PDF reading."""
    target_ident = req.identifier.strip()
    if not target_ident:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Identifier cannot be empty.")

    try:
        pdf_url = None
        title = target_ident
        authors = []
        year = 2024
        abstract = ""

        # 1. Check if an arXiv ID or arXiv URL
        arxiv_id = extract_clean_arxiv_id(target_ident)
        if arxiv_id or "arxiv.org" in target_ident.lower():
            clean_id = arxiv_id or target_ident.split("/abs/")[-1].split("/pdf/")[-1].replace(".pdf", "").strip()
            pdf_url = f"https://arxiv.org/pdf/{clean_id}.pdf"

            try:
                resolved = await resolver.resolve(clean_id)
                if resolved:
                    title = resolved.title or title
                    authors = [a.name for a in resolved.authors]
                    year = resolved.year or year
                    abstract = resolved.abstract or abstract
                    if resolved.pdf_url:
                        pdf_url = resolved.pdf_url
            except Exception as e:
                logger.warning("[PaperImport] Resolver metadata fetch error for arXiv ID %s: %s", clean_id, e)

        # 2. Check if direct URL to a PDF
        elif target_ident.lower().startswith("http://") or target_ident.lower().startswith("https://"):
            if target_ident.lower().endswith(".pdf") or "/pdf" in target_ident.lower():
                pdf_url = target_ident
            try:
                resolved = await resolver.resolve(target_ident)
                if resolved:
                    title = resolved.title or title
                    authors = [a.name for a in resolved.authors]
                    year = resolved.year or year
                    abstract = resolved.abstract or abstract
                    if resolved.pdf_url:
                        pdf_url = resolved.pdf_url
            except Exception as e:
                logger.warning("[PaperImport] Resolver metadata fetch error: %s", e)

        # 3. Resolve via generic DOI or title
        else:
            try:
                resolved = await resolver.resolve(target_ident)
                if resolved:
                    title = resolved.title or title
                    authors = [a.name for a in resolved.authors]
                    year = resolved.year or year
                    abstract = resolved.abstract or abstract
                    if resolved.pdf_url:
                        pdf_url = resolved.pdf_url
            except Exception as e:
                logger.warning("[PaperImport] Resolver metadata fetch error: %s", e)

        if not pdf_url and arxiv_id:
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

        clean_slug = re.sub(r"[^a-z0-9]+", "-", (arxiv_id or target_ident).lower())[:25]
        paper_id = f"import-{clean_slug}"

        return {
            "status": "success",
            "paper": {
                "id": paper_id,
                "title": title,
                "authors": authors or ["Authors listed in publication"],
                "affiliations": [],
                "year": year,
                "abstract": abstract,
                "source": "arXiv" if (arxiv_id or "arxiv" in target_ident.lower()) else "Imported URL",
                "pdf_url": pdf_url,
                "arxiv_id": arxiv_id or "",
                "url": target_ident if target_ident.startswith("http") else (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else f"https://doi.org/{target_ident}"),
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[PaperImport] Import failed: %s", e)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Import error: {e}")


@router.get("/artifacts/{identifier:path}")
async def get_paper_artifacts_endpoint(identifier: str):
    """Fetch linked benchmarks (Papers with Code), code repositories (GitHub/CatalyzeX), and ML models/datasets (Hugging Face)."""
    clean_target = identifier.strip()
    if not clean_target:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Identifier cannot be empty.")

    clean_arxiv = extract_clean_arxiv_id(clean_target)
    title = clean_target if not clean_arxiv else None

    from src.engines.paperswithcode import PapersWithCodeClient
    pwc_client = PapersWithCodeClient()

    benchmarks_raw = await pwc_client.get_paper_benchmarks(arxiv_id=clean_arxiv, title=title)
    repos_raw = await pwc_client.get_code_repositories(arxiv_id=clean_arxiv, title=title)

    import httpx
    hf_models = []
    hf_datasets = []

    hf_headers = {"User-Agent": "ResearchCopilot/2.0"}
    async with httpx.AsyncClient(timeout=8.0, headers=hf_headers) as client:
        # A. ArXiv direct mapping if arXiv ID is available
        if clean_arxiv:
            try:
                hf_arxiv_url = f"https://huggingface.co/api/arxiv/{clean_arxiv}/repos"
                r = await client.get(hf_arxiv_url)
                if r.status_code == 200:
                    d = r.json()
                    for m in d.get("models", [])[:6]:
                        hf_models.append({
                            "id": m.get("id"),
                            "name": m.get("id"),
                            "pipeline_tag": m.get("pipeline_tag") or "Model",
                            "downloads": m.get("downloads", 0),
                            "likes": m.get("likes", 0),
                            "url": f"https://huggingface.co/{m.get('id')}",
                        })
                    for ds in d.get("datasets", [])[:6]:
                        hf_datasets.append({
                            "id": ds.get("id"),
                            "name": ds.get("id"),
                            "downloads": ds.get("downloads", 0),
                            "likes": ds.get("likes", 0),
                            "url": f"https://huggingface.co/datasets/{ds.get('id')}",
                        })
            except Exception as e:
                logger.debug("[HF] Direct arXiv lookup notice: %s", e)

        # B. If no direct models/datasets found, search HF by title/keyword
        if not hf_models and not hf_datasets:
            search_query = clean_arxiv or (clean_target[:40] if len(clean_target) > 5 else None)
            if search_query:
                try:
                    m_resp = await client.get("https://huggingface.co/api/models", params={"search": search_query, "limit": 4})
                    if m_resp.status_code == 200:
                        for m in m_resp.json():
                            hf_models.append({
                                "id": m.get("id"),
                                "name": m.get("id"),
                                "pipeline_tag": m.get("pipeline_tag") or "Model",
                                "downloads": m.get("downloads", 0),
                                "likes": m.get("likes", 0),
                                "url": f"https://huggingface.co/{m.get('id')}",
                            })
                    d_resp = await client.get("https://huggingface.co/api/datasets", params={"search": search_query, "limit": 4})
                    if d_resp.status_code == 200:
                        for ds in d_resp.json():
                            hf_datasets.append({
                                "id": ds.get("id"),
                                "name": ds.get("id"),
                                "downloads": ds.get("downloads", 0),
                                "likes": ds.get("likes", 0),
                                "url": f"https://huggingface.co/datasets/{ds.get('id')}",
                            })
                except Exception as e:
                    logger.debug("[HF] Search lookup notice: %s", e)

    benchmarks_out = []
    for b in benchmarks_raw:
        benchmarks_out.append({
            "task": b.task,
            "dataset": b.dataset,
            "metric": b.metric,
            "value": b.value,
            "model": b.model,
            "source": b.source,
            "repository_url": b.repository_url,
        })

    repos_out = []
    for r in repos_raw:
        repos_out.append({
            "url": r.url,
            "is_official": r.is_official,
            "framework": r.framework or "PyTorch",
            "stars": r.stars or 0,
        })

    return {
        "identifier": clean_target,
        "arxiv_id": clean_arxiv,
        "benchmarks": benchmarks_out,
        "code_repositories": repos_out,
        "hf_models": hf_models,
        "hf_datasets": hf_datasets,
        "total_artifacts": len(benchmarks_out) + len(repos_out) + len(hf_models) + len(hf_datasets),
    }


@router.get("/{paper_id}/file")
async def get_paper_file(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Serve the persisted PDF for an uploaded paper, strictly confined to uploads_dir."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' not found.",
        )

    uploads_root = Path(settings.uploads_dir).resolve()
    candidates: List[Path] = []
    if paper.file_path:
        candidates.append(Path(paper.file_path))
    if paper.file_hash and paper.file_hash.isalnum():
        candidates.append(uploads_root / f"{paper.file_hash}.pdf")

    resolved_target: Optional[Path] = None
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(uploads_root) and resolved.is_file():
            resolved_target = resolved
            break

    if resolved_target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"PDF file for paper '{paper_id}' is not available.",
        )

    return FileResponse(
        path=str(resolved_target),
        media_type="application/pdf",
        filename=f"{paper.id}.pdf",
    )

