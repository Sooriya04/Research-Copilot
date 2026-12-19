import uuid
from pathlib import Path
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.core.config import settings
from src.core.database import get_db
from src.core.models import LibraryPaperModel, WorkspaceModel, WorkspacePaperModel, utcnow

router = APIRouter(prefix="/api/v1/library", tags=["Library Papers"])

VALID_ORIGINS = {"uploaded", "imported", "curated"}


def _clean_opt_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _paper_to_out(paper: LibraryPaperModel) -> "LibraryPaperOut":
    links = getattr(paper, "workspace_links", None) or []
    return LibraryPaperOut(
        id=paper.id,
        title=paper.title,
        authors=list(paper.authors_json or []),
        year=paper.year,
        doi=paper.doi,
        arxiv_id=paper.arxiv_id,
        abstract=paper.abstract or "",
        url=paper.url,
        pdf_url=paper.pdf_url,
        origin=paper.origin or "imported",
        is_saved=bool(paper.is_saved),
        saved_at=paper.saved_at.isoformat() if paper.saved_at else None,
        total_pages=paper.total_pages or 1,
        file_hash=paper.file_hash,
        file_path=paper.file_path,
        workspace_ids=sorted(link.workspace_id for link in links),
        created_at=paper.created_at.isoformat() if paper.created_at else "",
        updated_at=paper.updated_at.isoformat() if paper.updated_at else "",
    )


class LibraryPaperOut(BaseModel):
    id: str
    title: str
    authors: List[str] = Field(default_factory=list)
    year: Optional[int] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: str = ""
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: str
    is_saved: bool
    saved_at: Optional[str] = None
    total_pages: int = 1
    file_hash: Optional[str] = None
    file_path: Optional[str] = None
    workspace_ids: List[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class LibraryPaperListOut(BaseModel):
    papers: List[LibraryPaperOut]
    total: int
    limit: int
    offset: int


class LibraryPaperUpsertIn(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = Field(default=None, ge=1000, le=3000)
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: Optional[Literal["uploaded", "imported", "curated"]] = None
    is_saved: Optional[bool] = None
    total_pages: Optional[int] = Field(default=None, ge=1)
    file_hash: Optional[str] = None
    file_path: Optional[str] = None
    workspace_id: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Paper title cannot be empty.")
        return cleaned


class LibraryPaperPatchIn(BaseModel):
    title: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = Field(default=None, ge=1000, le=3000)
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: Optional[Literal["uploaded", "imported", "curated"]] = None
    is_saved: Optional[bool] = None
    total_pages: Optional[int] = Field(default=None, ge=1)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Paper title cannot be empty.")
        return cleaned


async def _find_existing_paper(
    db: AsyncSession,
    *,
    paper_id: Optional[str],
    doi: Optional[str],
    arxiv_id: Optional[str],
) -> Optional[LibraryPaperModel]:
    if paper_id:
        by_id = (
            await db.execute(
                select(LibraryPaperModel)
                .options(selectinload(LibraryPaperModel.workspace_links))
                .where(LibraryPaperModel.id == paper_id)
            )
        ).scalar_one_or_none()
        if by_id is not None:
            return by_id

    clauses = []
    if doi:
        clauses.append(LibraryPaperModel.doi == doi)
    if arxiv_id:
        clauses.append(LibraryPaperModel.arxiv_id == arxiv_id)
    if not clauses:
        return None

    return (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(or_(*clauses))
            .limit(1)
        )
    ).scalar_one_or_none()


def _merge_paper_metadata(paper: LibraryPaperModel, req: LibraryPaperUpsertIn, *, doi: Optional[str], arxiv_id: Optional[str]) -> None:
    """Merge incoming metadata without overwriting existing fields with missing/empty values."""
    now = utcnow()
    if req.title and not (paper.title or "").strip():
        paper.title = req.title
    elif req.title and paper.title == "Untitled Paper":
        paper.title = req.title
    if req.authors:
        paper.authors_json = list(req.authors)
    if req.year is not None and paper.year is None:
        paper.year = req.year
    if doi and not paper.doi:
        paper.doi = doi
    if arxiv_id and not paper.arxiv_id:
        paper.arxiv_id = arxiv_id
    if _clean_opt_str(req.abstract) and not (paper.abstract or "").strip():
        paper.abstract = _clean_opt_str(req.abstract) or ""
    if _clean_opt_str(req.url) and not paper.url:
        paper.url = _clean_opt_str(req.url)
    if _clean_opt_str(req.pdf_url) and not paper.pdf_url:
        paper.pdf_url = _clean_opt_str(req.pdf_url)
    if req.total_pages is not None and (paper.total_pages is None or paper.total_pages <= 1):
        paper.total_pages = req.total_pages
    if _clean_opt_str(req.file_hash) and not paper.file_hash:
        paper.file_hash = _clean_opt_str(req.file_hash)
    if _clean_opt_str(req.file_path) and not paper.file_path:
        paper.file_path = _clean_opt_str(req.file_path)
    if req.is_saved is True and not paper.is_saved:
        paper.is_saved = True
        if paper.saved_at is None:
            paper.saved_at = now
    paper.updated_at = now


@router.get("/papers", response_model=LibraryPaperListOut)
async def list_library_papers(
    origin: Optional[str] = Query(default=None),
    saved: Optional[bool] = Query(default=None),
    workspace_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List global library papers with optional origin, saved, workspace_id, and search filters."""
    norm_origin = _clean_opt_str(origin)
    if norm_origin is not None:
        norm_origin = norm_origin.lower()
        if norm_origin not in VALID_ORIGINS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid origin '{origin}'. Expected one of: {', '.join(sorted(VALID_ORIGINS))}.",
            )

    norm_ws_id = _clean_opt_str(workspace_id)
    norm_q = _clean_opt_str(q)

    filters = []
    if norm_origin is not None:
        filters.append(LibraryPaperModel.origin == norm_origin)
    if saved is not None:
        filters.append(LibraryPaperModel.is_saved.is_(saved))
    if norm_q is not None:
        pattern = f"%{norm_q}%"
        filters.append(
            or_(
                LibraryPaperModel.title.ilike(pattern),
                LibraryPaperModel.abstract.ilike(pattern),
                LibraryPaperModel.doi.ilike(pattern),
                LibraryPaperModel.arxiv_id.ilike(pattern),
                cast(LibraryPaperModel.authors_json, String).ilike(pattern),
            )
        )

    base_stmt = select(LibraryPaperModel)
    count_stmt = select(func.count(func.distinct(LibraryPaperModel.id)))

    if norm_ws_id is not None:
        base_stmt = base_stmt.join(
            WorkspacePaperModel,
            WorkspacePaperModel.paper_id == LibraryPaperModel.id,
        ).where(WorkspacePaperModel.workspace_id == norm_ws_id)
        count_stmt = count_stmt.join(
            WorkspacePaperModel,
            WorkspacePaperModel.paper_id == LibraryPaperModel.id,
        ).where(WorkspacePaperModel.workspace_id == norm_ws_id)

    if filters:
        base_stmt = base_stmt.where(*filters)
        count_stmt = count_stmt.where(*filters)

    total = (await db.execute(count_stmt)).scalar() or 0
    rows = (
        await db.execute(
            base_stmt.options(selectinload(LibraryPaperModel.workspace_links))
            .order_by(LibraryPaperModel.updated_at.desc(), LibraryPaperModel.id.asc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    return LibraryPaperListOut(
        papers=[_paper_to_out(p) for p in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.post("/papers", response_model=LibraryPaperOut)
async def upsert_library_paper(
    req: LibraryPaperUpsertIn,
    db: AsyncSession = Depends(get_db),
):
    """Upsert a global library paper by canonical ID, DOI, or arXiv ID, merging metadata safely."""
    paper_id = _clean_opt_str(req.id)
    doi = _clean_opt_str(req.doi)
    arxiv_id = _clean_opt_str(req.arxiv_id)
    ws_id = _clean_opt_str(req.workspace_id)

    if ws_id is not None:
        ws = await db.get(WorkspaceModel, ws_id)
        if not ws:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Workspace '{ws_id}' not found.",
            )

    paper = await _find_existing_paper(db, paper_id=paper_id, doi=doi, arxiv_id=arxiv_id)

    if paper is not None:
        _merge_paper_metadata(paper, req, doi=doi, arxiv_id=arxiv_id)
        await db.commit()
    else:
        if not req.title:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Paper 'title' is required when creating a new library paper.",
            )
        canonical_id = paper_id or (
            f"doi:{doi}" if doi else (f"arxiv:{arxiv_id}" if arxiv_id else f"paper-{uuid.uuid4().hex[:12]}")
        )
        now = utcnow()
        is_saved = bool(req.is_saved) if req.is_saved is not None else False
        paper = LibraryPaperModel(
            id=canonical_id,
            title=req.title,
            authors_json=list(req.authors or []),
            year=req.year,
            doi=doi,
            arxiv_id=arxiv_id,
            abstract=_clean_opt_str(req.abstract) or "",
            url=_clean_opt_str(req.url),
            pdf_url=_clean_opt_str(req.pdf_url),
            origin=req.origin or ("uploaded" if canonical_id.startswith("upload-") else "imported"),
            is_saved=is_saved,
            saved_at=now if is_saved else None,
            total_pages=req.total_pages or 1,
            file_hash=_clean_opt_str(req.file_hash),
            file_path=_clean_opt_str(req.file_path),
            created_at=now,
            updated_at=now,
        )
        db.add(paper)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            paper = await _find_existing_paper(db, paper_id=canonical_id, doi=doi, arxiv_id=arxiv_id)
            if paper is None:
                raise
            _merge_paper_metadata(paper, req, doi=doi, arxiv_id=arxiv_id)
            await db.commit()

    if ws_id is not None:
        existing_link = await db.get(WorkspacePaperModel, (ws_id, paper.id))
        if existing_link is None:
            db.add(WorkspacePaperModel(workspace_id=ws_id, paper_id=paper.id, added_at=utcnow()))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()

    refreshed = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper.id)
        )
    ).scalar_one()
    return _paper_to_out(refreshed)


@router.patch("/papers/{paper_id}", response_model=LibraryPaperOut)
async def patch_library_paper(
    paper_id: str,
    req: LibraryPaperPatchIn,
    db: AsyncSession = Depends(get_db),
):
    """Update metadata or saved status on an existing library paper."""
    paper = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper_id)
        )
    ).scalar_one_or_none()
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Library paper '{paper_id}' not found.",
        )

    if req.title is not None:
        paper.title = req.title
    if req.authors is not None:
        paper.authors_json = list(req.authors)
    if req.year is not None:
        paper.year = req.year
    if req.doi is not None:
        paper.doi = _clean_opt_str(req.doi)
    if req.arxiv_id is not None:
        paper.arxiv_id = _clean_opt_str(req.arxiv_id)
    if req.abstract is not None:
        paper.abstract = req.abstract
    if req.url is not None:
        paper.url = _clean_opt_str(req.url)
    if req.pdf_url is not None:
        paper.pdf_url = _clean_opt_str(req.pdf_url)
    if req.origin is not None:
        paper.origin = req.origin
    if req.total_pages is not None:
        paper.total_pages = req.total_pages
    if req.is_saved is not None:
        paper.is_saved = req.is_saved
        paper.saved_at = (paper.saved_at or utcnow()) if req.is_saved else None

    paper.updated_at = utcnow()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another library paper already uses that DOI or arXiv ID.",
        ) from exc

    refreshed = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper_id)
        )
    ).scalar_one()
    return _paper_to_out(refreshed)


@router.delete("/papers/{paper_id}")
async def delete_library_paper(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete a global library paper, cascade-delete workspace memberships, and unlink unreferenced PDF file."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Library paper '{paper_id}' not found.",
        )
    file_hash = paper.file_hash
    file_path = paper.file_path
    await db.delete(paper)
    await db.commit()

    if file_hash or file_path:
        still_referenced = False
        if file_hash:
            ref_row = (
                await db.execute(
                    select(LibraryPaperModel.id).where(LibraryPaperModel.file_hash == file_hash).limit(1)
                )
            ).scalar_one_or_none()
            still_referenced = ref_row is not None
        if not still_referenced:
            uploads_root = Path(settings.uploads_dir).resolve()
            candidates: List[Path] = []
            if file_path:
                candidates.append(Path(file_path))
            if file_hash and file_hash.isalnum():
                candidates.append(uploads_root / f"{file_hash}.pdf")
            for cand in candidates:
                try:
                    resolved = cand.resolve()
                except OSError:
                    continue
                if resolved.is_relative_to(uploads_root) and resolved.is_file():
                    resolved.unlink(missing_ok=True)
                    break

    return {"status": "deleted", "id": paper_id}


@router.put("/papers/{paper_id}/workspaces/{workspace_id}")
async def add_paper_to_workspace(
    paper_id: str,
    workspace_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Associate a library paper with a workspace (idempotent)."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Library paper '{paper_id}' not found.",
        )
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{workspace_id}' not found.",
        )

    existing = await db.get(WorkspacePaperModel, (workspace_id, paper_id))
    if existing is None:
        db.add(WorkspacePaperModel(workspace_id=workspace_id, paper_id=paper_id, added_at=utcnow()))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()

    return {"status": "linked", "paper_id": paper_id, "workspace_id": workspace_id}


@router.delete("/papers/{paper_id}/workspaces/{workspace_id}")
async def remove_paper_from_workspace(
    paper_id: str,
    workspace_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Remove a library paper's association with a workspace without deleting the global paper."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Library paper '{paper_id}' not found.",
        )
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{workspace_id}' not found.",
        )

    link = await db.get(WorkspacePaperModel, (workspace_id, paper_id))
    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' is not linked to workspace '{workspace_id}'.",
        )

    await db.delete(link)
    await db.commit()
    return {"status": "unlinked", "paper_id": paper_id, "workspace_id": workspace_id}


@router.get("/papers/{paper_id}/file")
async def get_library_paper_file(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Serve the persisted PDF for an uploaded library paper, strictly confined to uploads_dir."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Library paper '{paper_id}' not found.",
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
            detail=f"PDF file for library paper '{paper_id}' is not available.",
        )

    return FileResponse(
        path=str(resolved_target),
        media_type="application/pdf",
        filename=f"{paper.id}.pdf",
    )
