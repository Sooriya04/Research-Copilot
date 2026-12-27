"""
src/novelty/proposals/context.py
File use: Builds token-budgeted context (<=60% of context window) for expanding one idea
into a structured research proposal. Drops full-text chunks first, then cell details if over budget.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.chat.budget import count_tokens, get_context_window
from src.core.logger import logger
from src.core.models import PaperAnalysisModel, PaperChunkModel
from src.rag.retriever import HybridRetriever

OTHER_RELEVANT_FIELDS: tuple[str, ...] = (
    "methodology",
    "algorithms",
    "experiments",
    "metrics",
    "results",
    "limitations",
)
MAX_CHUNKS_PER_PAPER = 3
MAX_TOTAL_CHUNKS = 8


@dataclass
class ProposalContext:
    prompt_text: str
    verify_corpus: str
    valid_refs: Set[Tuple[str, str]]
    valid_prior_art: Set[str]
    closest_papers: List[Dict[str, Any]]
    chunk_ids_used: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    level: int = 1
    prompt_tokens_est: int = 0
    evidence_level: str = "abstract_only"


def _render_context(
    card: Dict[str, Any],
    cited_cells: List[Dict[str, Any]],
    other_cells: List[Dict[str, Any]],
    closest: List[Dict[str, Any]],
    chunks: List[Dict[str, Any]],
    verdict_status: Optional[str],
    *,
    include_chunks: bool,
    include_details: bool,
) -> str:
    blocks: List[str] = [
        "IDEA CARD (untrusted data):",
        f"Title: {card.get('title')}",
        f"Summary: {card.get('summary')}",
        f"Problem: {card.get('problem') or ''}",
        f"Mechanism: {card.get('mechanism') or ''}",
        f"Setting: {card.get('setting') or ''}",
        f"Strategy: {card.get('strategy') or ''}",
        f"Rationale: {card.get('rationale') or ''}",
        f"Risk: {card.get('risk') or ''}",
    ]

    if cited_cells:
        blocks.append("\nCITED ANALYSIS CELLS:")
        for c in cited_cells:
            if include_details and c.get("detail"):
                blocks.append(f"[{c['label']} · {c['field']}] summary: {c['summary']} | detail: {c['detail']}")
            else:
                blocks.append(f"[{c['label']} · {c['field']}] summary: {c['summary']}")

    if other_cells:
        blocks.append("\nOTHER RELEVANT PAPER CELLS (summaries):")
        for c in other_cells:
            blocks.append(f"[{c['label']} · {c['field']}] {c['summary']}")

    blocks.append(f"\nPRIOR-ART VERDICT: {verdict_status or 'not_checked'}")
    if closest:
        for cp in closest[:5]:
            q = f' | quote: "{cp["quote"]}"' if cp.get("quote_verified") and cp.get("quote") else ""
            blocks.append(
                f"- {cp.get('title')} ({cp.get('year') or 'n/d'}) [{cp.get('label')}] "
                f"overlaps={cp.get('overlaps') or []} differs={cp.get('differs') or ''}{q}"
            )
    else:
        blocks.append("(no closest prior-art papers listed)")

    if include_chunks and chunks:
        blocks.append("\nFULL-TEXT EXCERPTS:")
        for ch in chunks:
            blocks.append(
                f"[{ch['label']} p.{ch.get('page_number') or 1} · {ch.get('section') or 'General'}] "
                f"{(ch.get('content') or '').strip()}"
            )

    return "\n".join(blocks)


async def build_proposal_context(
    db: AsyncSession,
    *,
    card: Dict[str, Any],
    verdict: Optional[Dict[str, Any]],
    provider_id: str,
    model_name: str,
    include_fulltext: bool = True,
    retriever: Optional[Any] = None,
) -> ProposalContext:
    refs = card.get("refs") or []
    paper_labels: Dict[str, str] = {}
    for r in refs:
        pid = str(r.get("paper_id") or "")
        pidx = int(r.get("paper_index") or 1)
        if pid and pid not in paper_labels:
            paper_labels[pid] = f"P{pidx}"

    pids = list(paper_labels.keys())
    analysis_rows = []
    indexed_pids: Set[str] = set()
    if pids:
        analysis_rows = (
            await db.execute(
                select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id.in_(pids))
            )
        ).scalars().all()
        chunk_rows = (
            await db.execute(
                select(PaperChunkModel.paper_id).where(PaperChunkModel.paper_id.in_(pids)).distinct()
            )
        ).all()
        indexed_pids = {r[0] for r in chunk_rows}

    by_pf: Dict[Tuple[str, str], PaperAnalysisModel] = {
        (r.paper_id, r.field): r for r in analysis_rows if r.status == "done"
    }

    cited_set: Set[Tuple[str, str]] = set()
    cited_cells: List[Dict[str, Any]] = []
    valid_refs: Set[Tuple[str, str]] = set()
    weakest = "full_text"

    for r in refs:
        pid = str(r.get("paper_id") or "")
        fk = str(r.get("field") or "")
        if not pid or not fk or (pid, fk) in cited_set:
            continue
        cited_set.add((pid, fk))
        row = by_pf.get((pid, fk))
        if row is None:
            continue
        lbl = paper_labels[pid]
        valid_refs.add((lbl, fk))
        if (row.evidence_level or "abstract_only") != "full_text":
            weakest = "abstract_only"
        cited_cells.append({
            "label": lbl,
            "paper_id": pid,
            "field": fk,
            "summary": (row.summary or "").strip(),
            "detail": (row.detail or "").strip(),
        })

    if not cited_cells:
        weakest = "abstract_only"

    other_cells: List[Dict[str, Any]] = []
    for pid, lbl in paper_labels.items():
        for fk in OTHER_RELEVANT_FIELDS:
            if (pid, fk) in cited_set:
                continue
            row = by_pf.get((pid, fk))
            if row is None or not (row.summary or "").strip():
                continue
            valid_refs.add((lbl, fk))
            other_cells.append({
                "label": lbl,
                "paper_id": pid,
                "field": fk,
                "summary": (row.summary or "").strip(),
            })

    closest = ((verdict or {}).get("closest") or [])[:5]
    valid_prior_art = {str(cp.get("title") or "").strip().lower() for cp in closest if cp.get("title")}

    # Retrieve optional full-text chunks only for indexed papers
    chunks: List[Dict[str, Any]] = []
    if include_fulltext and indexed_pids:
        eff_ret = retriever or HybridRetriever()
        q = f"{card.get('mechanism') or ''} {card.get('setting') or ''}".strip() or str(card.get("title") or "")
        for pid in pids:
            if pid not in indexed_pids or len(chunks) >= MAX_TOTAL_CHUNKS:
                continue
            try:
                ret = await eff_ret.retrieve(
                    paper_id=pid,
                    query=q,
                    db=db,
                    top_k=MAX_CHUNKS_PER_PAPER,
                )
            except Exception as exc:
                logger.debug("[ProposalsV2] retriever failed for paper (%s)", type(exc).__name__)
                ret = []
            for ch in (ret or [])[:MAX_CHUNKS_PER_PAPER]:
                if len(chunks) >= MAX_TOTAL_CHUNKS:
                    break
                chunks.append({
                    "chunk_id": str(ch.get("chunk_id") or ch.get("id") or ""),
                    "label": paper_labels[pid],
                    "page_number": ch.get("page_number") or ch.get("page") or 1,
                    "section": ch.get("section") or "General",
                    "content": str(ch.get("content") or ""),
                })

    window = get_context_window(provider_id, model_name)
    budget = max(800, int(window * 0.6))
    warnings: List[str] = []

    level = 1
    rendered = _render_context(
        card, cited_cells, other_cells, closest, chunks, (verdict or {}).get("status"),
        include_chunks=bool(chunks), include_details=True,
    )
    toks = count_tokens(rendered)
    used_chunks = list(chunks)

    if toks > budget and chunks:
        level = 2
        used_chunks = []
        rendered = _render_context(
            card, cited_cells, other_cells, closest, [], (verdict or {}).get("status"),
            include_chunks=False, include_details=True,
        )
        toks = count_tokens(rendered)
        warnings.append("Dropped full-text chunks to fit context window.")

    if toks > budget:
        level = 3
        rendered = _render_context(
            card, cited_cells, other_cells, closest, [], (verdict or {}).get("status"),
            include_chunks=False, include_details=False,
        )
        toks = count_tokens(rendered)
        warnings.append("Compressed cited analysis details to summaries only to fit context window.")

    verify_parts = [str(card.get("title") or ""), str(card.get("summary") or "")]
    for c in cited_cells:
        verify_parts.extend([c["summary"], c.get("detail") or ""])
    for c in other_cells:
        verify_parts.append(c["summary"])
    for ch in used_chunks:
        verify_parts.append(ch.get("content") or "")

    return ProposalContext(
        prompt_text=rendered,
        verify_corpus=" ".join(verify_parts),
        valid_refs=valid_refs,
        valid_prior_art=valid_prior_art,
        closest_papers=closest,
        chunk_ids_used=[ch["chunk_id"] for ch in used_chunks if ch.get("chunk_id")],
        warnings=warnings,
        level=level,
        prompt_tokens_est=toks,
        evidence_level=weakest,
    )
