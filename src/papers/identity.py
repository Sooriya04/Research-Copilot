"""
src/papers/identity.py
File use: Paper ID normalization and cross-table identity resolution across chunks, papers, paper_cache, library_papers, canonical_papers, and workspaces.state_json.
- normalize_paper_id: Pure normalizer turning OpenAlex URLs, arXiv URLs/IDs, DOI URLs/prefixes, and upload IDs into NormalizedId(kind, value).
- resolve_paper: Resolves any ID form across all metadata tables (with 60s in-process TTL cache), merges fields, and prefers chunk-owning aliases as state='indexed'.
- clear_resolve_cache: Clears the in-process TTL cache (used by tests and ingestion).
"""

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.logger import logger
from src.core.models import (
    LibraryPaperModel,
    PaperAliasModel,
    PaperCacheModel,
    PaperChunkModel,
    PaperDocumentModel,
    WorkspaceModel,
)

RESOLVE_CACHE_TTL_SECONDS = 60.0
_MAX_WORKSPACES_SCAN = 20

_OPENALEX_RE = re.compile(r"^(?:https?://(?:www\.)?openalex\.org/|openalex:)(W\d+)$", re.IGNORECASE)
_ARXIV_URL_RE = re.compile(
    r"^https?://(?:export\.)?arxiv\.org/(?:abs|pdf|html)/([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?$",
    re.IGNORECASE,
)
_ARXIV_PREFIX_RE = re.compile(
    r"^(?:arxiv:)?([a-z\-]+(?:\.[a-z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?$",
    re.IGNORECASE,
)
_DOI_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?(10\.\d{4,9}/\S+)$", re.IGNORECASE)
_UPLOAD_RE = re.compile(r"^upload-(.+)$", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class NormalizedId(NamedTuple):
    kind: str
    value: str


@dataclass
class ResolvedPaper:
    canonical_id: str
    requested_id: str
    title: Optional[str] = None
    abstract: str = ""
    authors: List[str] = field(default_factory=list)
    year: Optional[int] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    openalex_id: Optional[str] = None
    pdf_url: Optional[str] = None
    state: str = "abstract_only"  # "indexed" | "abstract_only"
    source: str = "workspace"  # "chunks" | "paper_cache" | "library" | "canonical" | "workspace"


_RESOLVE_CACHE: Dict[Tuple[str, str, str], Tuple[float, Optional[ResolvedPaper]]] = {}


def clear_resolve_cache() -> None:
    """Clear the in-process paper resolution TTL cache."""
    _RESOLVE_CACHE.clear()


def invalidate_resolve_cache_for(paper_id: str) -> None:
    """Drop cached resolve_paper entries matching paper_id (by normalized id or canonical_id)."""
    norm = normalize_paper_id(paper_id)
    for key in list(_RESOLVE_CACHE.keys()):
        entry = _RESOLVE_CACHE.get(key)
        resolved = entry[1] if entry else None
        if (key[0], key[1]) == (norm.kind, norm.value) or (
            resolved is not None and resolved.canonical_id == paper_id
        ):
            _RESOLVE_CACHE.pop(key, None)


def choose_canonical_id(
    requested_id: str,
    *,
    doi: Optional[str] = None,
    arxiv_id: Optional[str] = None,
    openalex_id: Optional[str] = None,
    upload_id: Optional[str] = None,
    chunk_owner: Optional[str] = None,
) -> str:
    """Choose canonical paper_id for new ingests while preserving existing chunk owners."""
    if chunk_owner:
        return str(chunk_owner).strip()
    if upload_id and str(upload_id).strip().startswith("upload-"):
        return str(upload_id).strip()
    req_norm = normalize_paper_id(requested_id)
    if req_norm.kind == "upload" and len(req_norm.value) == 64:
        return f"upload-{req_norm.value}"
    if arxiv_id:
        ax = normalize_paper_id(arxiv_id)
        if ax.kind == "arxiv" and ax.value:
            return ax.value
    if doi:
        dn = normalize_paper_id(doi)
        if dn.kind == "doi" and dn.value:
            return dn.value
    if openalex_id:
        oa = normalize_paper_id(openalex_id)
        if oa.kind == "openalex" and oa.value:
            return oa.value
    return str(requested_id or "").strip()


async def register_aliases(
    db: AsyncSession,
    canonical_id: str,
    ids_dict: Dict[str, Any],
) -> None:
    """Idempotently persist normalized aliases pointing to canonical_id. Best-effort, never raises."""
    canon = str(canonical_id or "").strip()
    if not canon or db is None:
        return
    pairs: Set[Tuple[str, str]] = set()

    def _add(raw_val: Any, forced_kind: Optional[str] = None) -> None:
        if not raw_val:
            return
        if isinstance(raw_val, (list, tuple, set)):
            for item in raw_val:
                _add(item, forced_kind=forced_kind)
            return
        s = str(raw_val).strip()
        if not s:
            return
        n = normalize_paper_id(s)
        kind = forced_kind or n.kind
        val = n.value if (forced_kind is None or n.kind == forced_kind) else s
        if val:
            pairs.add((kind, val))

    _add(canon)
    for k in ("doi", "arxiv_id", "arxiv", "openalex_id", "openalex", "upload_slug", "upload_sha", "upload_id", "raw_ids", "requested_id"):
        if k in ids_dict:
            if k == "doi":
                _add(ids_dict[k], forced_kind="doi")
            elif k in ("arxiv_id", "arxiv"):
                _add(ids_dict[k], forced_kind="arxiv")
            elif k in ("openalex_id", "openalex"):
                _add(ids_dict[k], forced_kind="openalex")
            elif k in ("upload_slug", "upload_sha", "upload_id"):
                v = str(ids_dict[k] or "").strip()
                if v and not v.startswith("upload-"):
                    v = f"upload-{v}"
                _add(v)
            else:
                _add(ids_dict[k])

    if not pairs:
        return

    try:
        for kind, val in pairs:
            existing = (
                await db.execute(
                    select(PaperAliasModel.paper_id).where(
                        PaperAliasModel.alias_kind == kind,
                        PaperAliasModel.alias_value == val,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if existing is None:
                db.add(PaperAliasModel(alias_kind=kind, alias_value=val, paper_id=canon))
        await db.commit()
    except Exception as exc:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.debug("[PaperIdentity] register_aliases skipped: %s", exc)


async def lookup_alias(db: AsyncSession, raw_id: str) -> Optional[str]:
    """Indexed lookup returning canonical paper_id if raw_id is registered in paper_aliases."""
    norm = normalize_paper_id(raw_id)
    if not norm.value:
        return None
    try:
        found = (
            await db.execute(
                select(PaperAliasModel.paper_id)
                .where(
                    PaperAliasModel.alias_kind == norm.kind,
                    PaperAliasModel.alias_value == norm.value,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return found if isinstance(found, str) and found else None
    except Exception:
        return None


def normalize_paper_id(raw: Optional[str]) -> NormalizedId:
    """Normalize a paper identifier into NormalizedId(kind, value)."""
    s = str(raw or "").strip()
    if not s:
        return NormalizedId("raw", "")

    m_oa = _OPENALEX_RE.match(s)
    if m_oa:
        return NormalizedId("openalex", m_oa.group(1).upper())

    m_ax_url = _ARXIV_URL_RE.match(s)
    if m_ax_url:
        return NormalizedId("arxiv", m_ax_url.group(1).lower())

    m_ax = _ARXIV_PREFIX_RE.match(s)
    if m_ax:
        return NormalizedId("arxiv", m_ax.group(1).lower())

    m_doi = _DOI_RE.match(s)
    if m_doi:
        return NormalizedId("doi", m_doi.group(1).lower())

    m_up = _UPLOAD_RE.match(s)
    if m_up:
        return NormalizedId("upload", m_up.group(1))

    return NormalizedId("raw", s)


def _slugify_title(title: Optional[str], max_len: int = 25) -> str:
    """Mirror routes_paper_intelligence.py upload-<slug> heuristic."""
    return _SLUG_RE.sub("-", str(title or "").lower()).strip("-")[:max_len].strip("-")


def _normalize_authors(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                raw = parsed
            else:
                return [raw.strip()] if raw.strip() else []
        except Exception:
            return [raw.strip()] if raw.strip() else []
    out: List[str] = []
    if isinstance(raw, list):
        for a in raw:
            if isinstance(a, str) and a.strip():
                out.append(a.strip())
            elif isinstance(a, dict) and a.get("name"):
                out.append(str(a["name"]).strip())
    return out


def _merge_candidate(acc: Dict[str, Any], cand: Dict[str, Any]) -> None:
    """Merge metadata fields into acc, preferring the longest abstract and keeping pdf_url/ids."""
    if not acc.get("title") and cand.get("title"):
        acc["title"] = str(cand["title"]).strip()
    c_abs = str(cand.get("abstract") or "").strip()
    if len(c_abs) > len(str(acc.get("abstract") or "")):
        acc["abstract"] = c_abs
    if not acc.get("authors") and cand.get("authors"):
        acc["authors"] = list(cand["authors"])
    if acc.get("year") is None and cand.get("year") is not None:
        try:
            acc["year"] = int(cand["year"])
        except Exception:
            pass
    for key in ("doi", "arxiv_id", "openalex_id", "pdf_url"):
        val = cand.get(key)
        if not acc.get(key) and val:
            s_val = str(val).strip()
            if key == "doi":
                s_val = normalize_paper_id(s_val).value if normalize_paper_id(s_val).kind == "doi" else s_val.lower()
            elif key == "arxiv_id":
                s_val = normalize_paper_id(s_val).value if normalize_paper_id(s_val).kind == "arxiv" else s_val
            elif key == "openalex_id":
                s_val = normalize_paper_id(s_val).value if normalize_paper_id(s_val).kind == "openalex" else s_val
            acc[key] = s_val


def _collect_alias_strings(raw_id: str, acc: Dict[str, Any], known_ids: Set[str]) -> Set[str]:
    aliases: Set[str] = set(known_ids)
    if raw_id:
        aliases.add(raw_id)
    for k in ("doi", "arxiv_id", "openalex_id"):
        v = acc.get(k)
        if not v:
            continue
        aliases.add(v)
        if k == "doi":
            aliases.add(f"doi:{v}")
            aliases.add(f"https://doi.org/{v}")
        elif k == "arxiv_id":
            aliases.add(f"arxiv:{v}")
            aliases.add(f"https://arxiv.org/abs/{v}")
        elif k == "openalex_id":
            aliases.add(f"openalex:{v}")
            aliases.add(f"https://openalex.org/{v}")
    return {a for a in aliases if a}


def _match_workspace_paper(item: Dict[str, Any], target_norm: NormalizedId, target_ids: Set[NormalizedId]) -> bool:
    if not isinstance(item, dict):
        return False
    for key in ("id", "canonical_id", "doi", "arxiv_id", "openalex_id"):
        val = item.get(key)
        if not val:
            continue
        item_norm = normalize_paper_id(str(val))
        if item_norm == target_norm or item_norm in target_ids:
            return True
    return False


def _ids_match(candidate_norm: NormalizedId, target_norm: NormalizedId, target_ids: Set[NormalizedId]) -> bool:
    return bool(candidate_norm.value) and (candidate_norm == target_norm or candidate_norm in target_ids)


async def resolve_paper(
    db: AsyncSession,
    paper_id: str,
    workspace_id: Optional[str] = None,
    *,
    use_cache: bool = True,
) -> Optional[ResolvedPaper]:
    """Resolve any paper ID form across chunks, papers, paper_cache, library_papers, canonical_papers, and workspaces."""
    raw_id = str(paper_id or "").strip()
    if not raw_id or db is None:
        return None

    norm = normalize_paper_id(raw_id)
    ws_key = str(workspace_id or "").strip()
    cache_key = (norm.kind, norm.value, ws_key)
    now = time.monotonic()

    if use_cache:
        cached = _RESOLVE_CACHE.get(cache_key)
        if cached and (now - cached[0]) < RESOLVE_CACHE_TTL_SECONDS:
            return cached[1]

    acc: Dict[str, Any] = {
        "title": None,
        "abstract": "",
        "authors": [],
        "year": None,
        "doi": norm.value if norm.kind == "doi" else None,
        "arxiv_id": norm.value if norm.kind == "arxiv" else None,
        "openalex_id": norm.value if norm.kind == "openalex" else None,
        "pdf_url": None,
    }
    first_source: Optional[str] = None
    known_raw_ids: Set[str] = {raw_id}
    known_norms: Set[NormalizedId] = {norm}

    def _record_hit(source: str, candidate: Dict[str, Any], raw_ids: List[Optional[str]]) -> None:
        nonlocal first_source
        if first_source is None and candidate.get("title"):
            first_source = source
        _merge_candidate(acc, candidate)
        for rid in raw_ids:
            if rid:
                s_rid = str(rid).strip()
                if s_rid:
                    known_raw_ids.add(s_rid)
                    known_norms.add(normalize_paper_id(s_rid))
        for k in ("doi", "arxiv_id", "openalex_id"):
            val = acc.get(k)
            if val:
                known_norms.add(normalize_paper_id(val))

    # Helper to check chunks table for any known alias
    async def _find_chunk_owner(alias_ids: Set[str]) -> Optional[str]:
        if not alias_ids:
            return None
        try:
            # Exact requested id first
            exact = (
                await db.execute(
                    select(PaperChunkModel.paper_id).where(PaperChunkModel.paper_id == raw_id).limit(1)
                )
            ).scalar_one_or_none()
            if isinstance(exact, str) and exact:
                return exact
            other = sorted(a for a in alias_ids if a != raw_id)
            if other:
                found = (
                    await db.execute(
                        select(PaperChunkModel.paper_id).where(PaperChunkModel.paper_id.in_(other)).limit(1)
                    )
                ).scalar_one_or_none()
                if isinstance(found, str) and found:
                    return found
        except Exception as exc:
            logger.debug("[PaperIdentity] chunks lookup skipped: %s", exc)
        return None

    # Step (0): indexed paper_aliases lookup first
    alias_owner = await lookup_alias(db, raw_id)
    if alias_owner:
        known_raw_ids.add(alias_owner)
        known_norms.add(normalize_paper_id(alias_owner))

    # Step (a): papers (PaperDocumentModel) exact id first
    try:
        doc_rows = (
            await db.execute(
                select(PaperDocumentModel).where(PaperDocumentModel.id.in_(list(known_raw_ids)))
            )
        ).scalars().all()
        for doc in doc_rows:
            _record_hit(
                "chunks",
                {
                    "title": doc.title,
                    "abstract": doc.abstract or "",
                    "authors": _normalize_authors(doc.authors_json),
                    "doi": doc.doi,
                    "arxiv_id": doc.arxiv_id,
                    "pdf_url": (doc.metadata_json or {}).get("pdf_url") if isinstance(doc.metadata_json, dict) else None,
                },
                [doc.id, doc.doi, doc.arxiv_id],
            )
    except Exception as exc:
        logger.debug("[PaperIdentity] papers lookup skipped: %s", exc)

    # Step (b): paper_cache
    try:
        pc_rows = (await db.execute(select(PaperCacheModel))).scalars().all()
        for pc in pc_rows:
            if any(
                _ids_match(normalize_paper_id(v), norm, known_norms)
                for v in (pc.id, pc.doi, pc.arxiv_id, pc.openalex_id)
                if v
            ):
                pc_pdf = (pc.data_json or {}).get("pdf_url") if isinstance(pc.data_json, dict) else None
                _record_hit(
                    "paper_cache",
                    {
                        "title": pc.title,
                        "abstract": pc.abstract or "",
                        "authors": _normalize_authors(pc.authors_json),
                        "year": pc.year,
                        "doi": pc.doi,
                        "arxiv_id": pc.arxiv_id,
                        "openalex_id": pc.openalex_id,
                        "pdf_url": pc_pdf,
                    },
                    [pc.id, pc.doi, pc.arxiv_id, pc.openalex_id],
                )
    except Exception as exc:
        logger.debug("[PaperIdentity] paper_cache lookup skipped: %s", exc)

    # Step (c): library_papers (includes upload-<slug> -> upload-<sha256> title-slug heuristic)
    try:
        lib_rows = (await db.execute(select(LibraryPaperModel))).scalars().all()
        for lp in lib_rows:
            matched = any(
                _ids_match(normalize_paper_id(v), norm, known_norms)
                for v in (lp.id, lp.doi, lp.arxiv_id)
                if v
            )
            # Heuristic: upload-<slug> returned by POST /api/v1/paper/upload can match
            # upload-<sha256> stored in library_papers by comparing slugified title prefix.
            if not matched and norm.kind == "upload" and str(lp.id or "").startswith("upload-"):
                target_slug = norm.value.lower().strip("-")[:25].strip("-")
                title_slug = _slugify_title(lp.title, 25)
                if target_slug and title_slug and (target_slug == title_slug or title_slug.startswith(target_slug) or target_slug.startswith(title_slug)):
                    matched = True
            if matched:
                _record_hit(
                    "library",
                    {
                        "title": lp.title,
                        "abstract": lp.abstract or "",
                        "authors": _normalize_authors(lp.authors_json),
                        "year": lp.year,
                        "doi": lp.doi,
                        "arxiv_id": lp.arxiv_id,
                        "pdf_url": lp.pdf_url,
                    },
                    [lp.id, lp.doi, lp.arxiv_id],
                )
    except Exception as exc:
        logger.debug("[PaperIdentity] library_papers lookup skipped: %s", exc)

    # Step (d): canonical_papers (raw SQL so a missing table never raises)
    try:
        canon_rows = (
            await db.execute(
                text("SELECT canonical_id, title, abstract, doi, arxiv_id, openalex_id, year, pdf_url, authors_json FROM canonical_papers")
            )
        ).mappings().all()
        for row in canon_rows:
            if any(
                _ids_match(normalize_paper_id(row.get(k)), norm, known_norms)
                for k in ("canonical_id", "doi", "arxiv_id", "openalex_id")
                if row.get(k)
            ):
                _record_hit(
                    "canonical",
                    {
                        "title": row.get("title"),
                        "abstract": row.get("abstract") or "",
                        "authors": _normalize_authors(row.get("authors_json")),
                        "year": row.get("year"),
                        "doi": row.get("doi"),
                        "arxiv_id": row.get("arxiv_id"),
                        "openalex_id": row.get("openalex_id"),
                        "pdf_url": row.get("pdf_url"),
                    },
                    [row.get("canonical_id"), row.get("doi"), row.get("arxiv_id"), row.get("openalex_id")],
                )
    except Exception as exc:
        logger.debug("[PaperIdentity] canonical_papers lookup skipped: %s", exc)

    # Remember which norms existed before workspace scan; if workspaces discovers
    # new doi/arxiv/openalex aliases, re-scan paper_cache/library_papers/canonical_papers
    # once so longest abstract and pdf_url are merged regardless of starting ID.
    pre_ws_norms = set(known_norms)

    # Step (e): workspaces.state_json (active workspace first, else 20 most recently updated)
    try:
        if ws_key:
            ws_rows = (
                await db.execute(
                    select(WorkspaceModel.id, WorkspaceModel.state_json).where(WorkspaceModel.id == ws_key)
                )
            ).all()
        else:
            ws_rows = (
                await db.execute(
                    select(WorkspaceModel.id, WorkspaceModel.state_json)
                    .order_by(WorkspaceModel.updated_at.desc())
                    .limit(_MAX_WORKSPACES_SCAN)
                )
            ).all()

        for ws_id, raw_state in ws_rows:
            if not raw_state:
                continue
            try:
                state = json.loads(raw_state) if isinstance(raw_state, str) else raw_state
            except Exception:
                continue
            if not isinstance(state, dict):
                continue
            candidates: List[Dict[str, Any]] = []
            if isinstance(state.get("top_papers"), list):
                candidates.extend(p for p in state["top_papers"] if isinstance(p, dict))
            if isinstance(state.get("seed_paper"), dict):
                candidates.append(state["seed_paper"])
            for item in candidates:
                if _match_workspace_paper(item, norm, known_norms):
                    item_id = item.get("id")
                    item_oa = item.get("openalex_id")
                    if not item_oa and item_id and normalize_paper_id(str(item_id)).kind == "openalex":
                        item_oa = normalize_paper_id(str(item_id)).value
                    logger.debug("[PaperIdentity] Matched '%s' in workspace '%s'", raw_id, ws_id)
                    _record_hit(
                        "workspace",
                        {
                            "title": item.get("title"),
                            "abstract": item.get("abstract_full") or item.get("abstract") or "",
                            "authors": _normalize_authors(item.get("authors")),
                            "year": item.get("year"),
                            "doi": item.get("doi"),
                            "arxiv_id": item.get("arxiv_id"),
                            "openalex_id": item_oa,
                            "pdf_url": item.get("pdf_url"),
                        },
                        [item_id, item.get("doi"), item.get("arxiv_id"), item_oa],
                    )
    except Exception as exc:
        logger.debug("[PaperIdentity] workspaces lookup skipped: %s", exc)

    if known_norms - pre_ws_norms:
        try:
            pc_rows = (await db.execute(select(PaperCacheModel))).scalars().all()
            for pc in pc_rows:
                if any(_ids_match(normalize_paper_id(v), norm, known_norms) for v in (pc.id, pc.doi, pc.arxiv_id, pc.openalex_id) if v):
                    pc_pdf = (pc.data_json or {}).get("pdf_url") if isinstance(pc.data_json, dict) else None
                    _record_hit(
                        "paper_cache",
                        {"title": pc.title, "abstract": pc.abstract or "", "authors": _normalize_authors(pc.authors_json), "year": pc.year, "doi": pc.doi, "arxiv_id": pc.arxiv_id, "openalex_id": pc.openalex_id, "pdf_url": pc_pdf},
                        [pc.id, pc.doi, pc.arxiv_id, pc.openalex_id],
                    )
        except Exception as exc:
            logger.debug("[PaperIdentity] paper_cache alias rescan skipped: %s", exc)

        try:
            lib_rows = (await db.execute(select(LibraryPaperModel))).scalars().all()
            for lp in lib_rows:
                if any(_ids_match(normalize_paper_id(v), norm, known_norms) for v in (lp.id, lp.doi, lp.arxiv_id) if v):
                    _record_hit(
                        "library",
                        {"title": lp.title, "abstract": lp.abstract or "", "authors": _normalize_authors(lp.authors_json), "year": lp.year, "doi": lp.doi, "arxiv_id": lp.arxiv_id, "pdf_url": lp.pdf_url},
                        [lp.id, lp.doi, lp.arxiv_id],
                    )
        except Exception as exc:
            logger.debug("[PaperIdentity] library_papers alias rescan skipped: %s", exc)

        try:
            canon_rows = (
                await db.execute(
                    text("SELECT canonical_id, title, abstract, doi, arxiv_id, openalex_id, year, pdf_url, authors_json FROM canonical_papers")
                )
            ).mappings().all()
            for row in canon_rows:
                if any(_ids_match(normalize_paper_id(row.get(k)), norm, known_norms) for k in ("canonical_id", "doi", "arxiv_id", "openalex_id") if row.get(k)):
                    _record_hit(
                        "canonical",
                        {"title": row.get("title"), "abstract": row.get("abstract") or "", "authors": _normalize_authors(row.get("authors_json")), "year": row.get("year"), "doi": row.get("doi"), "arxiv_id": row.get("arxiv_id"), "openalex_id": row.get("openalex_id"), "pdf_url": row.get("pdf_url")},
                        [row.get("canonical_id"), row.get("doi"), row.get("arxiv_id"), row.get("openalex_id")],
                    )
        except Exception as exc:
            logger.debug("[PaperIdentity] canonical_papers alias rescan skipped: %s", exc)

    # Check papers again with discovered aliases (in case doc lives under a different alias)
    all_aliases = _collect_alias_strings(raw_id, acc, known_raw_ids)
    try:
        alias_docs = (
            await db.execute(
                select(PaperDocumentModel).where(PaperDocumentModel.id.in_(list(all_aliases)))
            )
        ).scalars().all()
        for doc in alias_docs:
            _record_hit(
                "chunks",
                {
                    "title": doc.title,
                    "abstract": doc.abstract or "",
                    "authors": _normalize_authors(doc.authors_json),
                    "doi": doc.doi,
                    "arxiv_id": doc.arxiv_id,
                },
                [doc.id, doc.doi, doc.arxiv_id],
            )
    except Exception as exc:
        logger.debug("[PaperIdentity] alias papers lookup skipped: %s", exc)

    # Check chunks for ANY known alias -> indexed wins and owns canonical_id
    chunk_owner = await _find_chunk_owner(_collect_alias_strings(raw_id, acc, known_raw_ids))
    if chunk_owner:
        if not acc.get("title"):
            try:
                doc = await db.get(PaperDocumentModel, chunk_owner)
                if doc:
                    _merge_candidate(acc, {
                        "title": doc.title,
                        "abstract": doc.abstract or "",
                        "authors": _normalize_authors(doc.authors_json),
                        "doi": doc.doi,
                        "arxiv_id": doc.arxiv_id,
                    })
            except Exception:
                pass
        resolved = ResolvedPaper(
            canonical_id=chunk_owner,
            requested_id=raw_id,
            title=acc.get("title") or chunk_owner,
            abstract=acc.get("abstract") or "",
            authors=acc.get("authors") or [],
            year=acc.get("year"),
            doi=acc.get("doi"),
            arxiv_id=acc.get("arxiv_id"),
            openalex_id=acc.get("openalex_id"),
            pdf_url=acc.get("pdf_url"),
            state="indexed",
            source="chunks",
        )
    elif acc.get("title"):
        resolved = ResolvedPaper(
            canonical_id=raw_id,
            requested_id=raw_id,
            title=acc.get("title"),
            abstract=acc.get("abstract") or "",
            authors=acc.get("authors") or [],
            year=acc.get("year"),
            doi=acc.get("doi"),
            arxiv_id=acc.get("arxiv_id"),
            openalex_id=acc.get("openalex_id"),
            pdf_url=acc.get("pdf_url"),
            state="abstract_only",
            source=first_source or "workspace",
        )
    else:
        resolved = None

    if resolved is not None and (len(known_raw_ids) > 1 or sum(1 for k in ("doi", "arxiv_id", "openalex_id") if acc.get(k)) > 0):
        await register_aliases(
            db,
            resolved.canonical_id,
            {
                "doi": acc.get("doi"),
                "arxiv_id": acc.get("arxiv_id"),
                "openalex_id": acc.get("openalex_id"),
                "requested_id": raw_id,
                "raw_ids": list(known_raw_ids),
            },
        )

    if use_cache:
        _RESOLVE_CACHE[cache_key] = (now, resolved)
    return resolved
