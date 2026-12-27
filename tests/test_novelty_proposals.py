"""Offline tests for Task 5: src/novelty/proposals/* and /api/v1/novelty/proposals* endpoints."""

import asyncio
import json
from pathlib import Path
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.chat.errors import ChatError, ChatErrorCode
from src.core.database import Base
from src.core.models import PaperAnalysisModel, PaperChunkModel, PaperDocumentModel
from src.novelty.pipeline_v2 import NoveltyRunStore
from src.novelty.proposals import (
    MAX_VERSIONS_PER_IDEA,
    PROPOSAL_SYSTEM_PROMPT,
    ProposalV2Store,
    build_prior_art_note,
    build_proposal_context,
    edit_proposal,
    expand_idea,
    get_proposal_with_stale,
    render_proposal_markdown,
    reset_expand_locks,
    verify_proposal,
)
from src.providers.base import ProviderAuthenticationError, Usage


@pytest.fixture(autouse=True)
def _reset():
    reset_expand_locks()
    yield
    reset_expand_locks()


def _full_raw_proposal():
    return {
        "summary": "Reduce memory footprint using block-sparse adapters.",
        "problem_statement": {"text": "Memory grows quadratically on long sequences.", "grounding": [{"paper": "P1", "field": "limitations"}]},
        "motivation": {"text": "Single-GPU training requires lower memory.", "grounding": [{"paper": "P1", "field": "limitations"}]},
        "hypothesis": {"text": "Block-sparse adapters cut peak memory vs baseline on WikiText.", "grounding": []},
        "proposed_method": {"text": "1. Partition tokens. 2. Apply sparse adapter.", "grounding": [{"paper": "P1", "field": "methodology"}]},
        "technical_details": {"text": "Block size B with low-rank factor r.", "grounding": []},
        "difference_from_prior_art": {"text": "Focuses on block-sparse routing.", "grounding": []},
        "experiment_plan": {"text": "Train on WikiText with two ablations.", "grounding": [{"paper": "P1", "field": "experiments"}]},
        "expected_outcomes": {"text": "Lower peak memory usage expected.", "grounding": []},
        "risks_and_limitations": {"text": "May lose long-range recall.", "grounding": []},
        "datasets": {"items": [{"name": "WikiText", "source": "paper"}, {"name": "FakeBench", "source": "paper"}]},
        "baselines": {"items": [{"name": "LoRA", "source": "paper"}]},
        "metrics": {"items": [{"name": "Perplexity", "source": "paper"}]},
    }


async def _seed_run_and_paper(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p1", title="Paper One", abstract="Abs"))
        db.add(PaperChunkModel(id="p1_c0", paper_id="p1", chunk_index=0, content="WikiText LoRA Perplexity block sparse.", page_number=2, section="Method", token_count=6))
        for fk in ("limitations", "methodology", "experiments"):
            db.add(PaperAnalysisModel(
                paper_id="p1", field=fk, status="done",
                summary="Uses LoRA on WikiText measuring Perplexity.",
                detail="Memory grows quadratically past 32k tokens on WikiText with LoRA and Perplexity.",
                evidence_level="full_text",
            ))
        await db.commit()

    r_store = NoveltyRunStore(db_path=str(tmp_path / "runs.db"))
    p_store = ProposalV2Store(db_path=str(tmp_path / "props.db"))
    await r_store.create_run(run_id="r1", workspace_id="ws", paper_ids=["p1"], params={"provider": "groq", "model": "m"})
    card = {
        "id": "idea-1",
        "title": "Block-Sparse Low-Rank Adapters",
        "summary": "Cut memory with block-sparse adapters.",
        "problem": "Quadratic memory",
        "mechanism": "Block-sparse adapters",
        "setting": "Single GPU",
        "strategy": "gap_filling",
        "rationale": "P1 reports quadratic memory.",
        "risk": "Recall loss.",
        "refs": [{"paper_id": "p1", "paper_title": "Paper One", "paper_index": 1, "field": "limitations", "quote": "Memory grows quadratically", "quote_verified": True}],
        "evidence_level": "full_text",
    }
    verdict = {
        "status": "partial_overlap",
        "closest": [{"title": "SparseLoRA Method", "year": 2025, "label": "partial_overlap", "overlaps": ["mechanism"], "differs": "Uses dense routing instead of blocks.", "url": "https://example.com/sl"}],
        "summary": "Closest: SparseLoRA Method (2025).",
        "coverage": {"papers_searched": 25, "sources": [{"name": "openalex", "status": "ok", "count": 15}]},
    }
    await r_store.save_ideas_pending("r1", "ws", [{"id": "idea-1", "card": card, "refs_fingerprint": "fp1", "refs_snapshot": []}])
    await r_store.update_idea_check("r1", "idea-1", check_status="done", verdict_status="partial_overlap", verdict=verdict)
    await r_store.finish_run("r1", status="completed")
    return engine, factory, r_store, p_store, card, verdict


def test_prompt_and_no_newness_in_templates():
    assert "untrusted data" in PROPOSAL_SYSTEM_PROMPT.lower()
    assert "suggested" in PROPOSAL_SYSTEM_PROMPT.lower()
    assert "falsifiable" in PROPOSAL_SYSTEM_PROMPT.lower()

    note = build_prior_art_note({"status": "no_close_match", "coverage": {"papers_searched": 30, "sources": [{"name": "openalex", "status": "ok"}]}})
    assert re.search(r"\bnovel(?:ty)?\b", note, re.IGNORECASE) is None

    for pyf in Path("src/novelty/proposals").glob("*.py"):
        if pyf.name in ("service.py", "verify.py"):
            continue
        txt = "\n".join(
            ln for ln in pyf.read_text().splitlines()
            if not any(tok in ln for tok in ("src.novelty", "src/novelty", "novelty_", "Novelty"))
        )
        assert re.search(r"\bnovel(?:ty)?\b", txt, re.IGNORECASE) is None


def test_verify_proposal_rules_table():
    raw = _full_raw_proposal()
    raw["problem_statement"]["text"] = "Memory grows quadratically. This is a novel idea."
    raw["problem_statement"]["grounding"].append({"paper": "P99", "field": "ghost"})
    raw["expected_outcomes"]["text"] = "Expect faster runs. Achieves 99.7% accuracy."

    verdict = {
        "status": "partial_overlap",
        "closest": [{"title": "SparseLoRA Method", "year": 2025, "differs": "Uses dense routing"}],
        "coverage": {"papers_searched": 20, "sources": [{"name": "openalex", "status": "ok"}]},
    }
    prop, status = verify_proposal(
        card={"id": "idea-1", "title": "Block-Sparse", "summary": "Cut memory."},
        raw_proposal=raw,
        verdict=verdict,
        corpus="Memory grows quadratically on WikiText with LoRA and Perplexity.",
        valid_refs={("P1", "limitations"), ("P1", "methodology"), ("P1", "experiments")},
        valid_prior_art={"sparselora method"},
        closest_papers=verdict["closest"],
        evidence_level="full_text",
    )
    assert status == "done"
    assert "novel" not in prop["sections"]["problem_statement"]["text"].lower()
    assert len(prop["sections"]["problem_statement"]["grounding"]) == 1
    assert "Compared with SparseLoRA Method (2025):" in prop["sections"]["difference_from_prior_art"]["text"]
    assert "99.7%" not in prop["sections"]["expected_outcomes"]["text"]
    # FakeBench retagged to suggested
    ds_map = {d["name"]: d["source"] for d in prop["sections"]["datasets"]["items"]}
    assert ds_map["WikiText"] == "paper"
    assert ds_map["FakeBench"] == "suggested"


@pytest.mark.asyncio
async def test_expand_stream_cache_versioning_edit_stale_and_export(tmp_path):
    engine, factory, r_store, p_store, card, verdict = await _seed_run_and_paper(tmp_path)
    fake_ret = MagicMock()
    fake_ret.retrieve = AsyncMock(return_value=[{"chunk_id": "p1_c0", "page_number": 2, "section": "Method", "content": "WikiText LoRA Perplexity."}])

    class _StreamProv:
        async def stream_chat_ex(self, messages, **kwargs):
            raw = json.dumps(_full_raw_proposal())
            mid = len(raw) // 2
            yield raw[:mid]
            yield raw[mid:]
            yield Usage(prompt_tokens=100, completion_tokens=120)

    events = []

    async def _on_ev(stage, payload):
        events.append(stage)

    async with factory() as db:
        saved = await expand_idea(
            "r1", "idea-1", db=db, provider_instance=_StreamProv(),
            on_event=_on_ev, run_store=r_store, proposal_store=p_store, retriever=fake_ret,
        )
    assert saved["status"] == "done" and saved["version"] == 1
    assert "section" in events and "result" in events

    # Cached hit avoids LLM call
    async with factory() as db:
        cached = await expand_idea("r1", "idea-1", db=db, run_store=r_store, proposal_store=p_store)
    assert cached["cached"] is True and cached["version"] == 1

    # Edit creates v2, stores verbatim text + warning, 409 on stale base_version
    v2 = await edit_proposal(
        "r1", "idea-1", sections={"hypothesis": "A novel hypothesis with 10% gain."}, base_version=1, proposal_store=p_store
    )
    assert v2["version"] == 2 and v2["source"] == "edited"
    assert "novel" in v2["proposal"]["sections"]["hypothesis"]["text"].lower()
    assert "contains novelty claim" in v2["proposal"]["warnings"]
    with pytest.raises(ChatError) as conflict_exc:
        await edit_proposal("r1", "idea-1", sections={"hypothesis": "old base"}, base_version=1, proposal_store=p_store)
    assert conflict_exc.value.http_status == 409

    # Max 5 versions retained
    for _ in range(5):
        await p_store.insert_version(run_id="r1", idea_id="idea-1", status="done", proposal=v2["proposal"], provider="groq", model="m")
    versions = await p_store.list_versions("r1", "idea-1")
    assert len(versions) == MAX_VERSIONS_PER_IDEA

    # Markdown export
    md = render_proposal_markdown(v2["proposal"], closest_papers=verdict["closest"], model="m", created_at="2026-12-27")
    assert "# Block-Sparse Low-Rank Adapters" in md
    assert "## Closest Prior Art" in md
    assert "[SparseLoRA Method](https://example.com/sl)" in md

    # Stale detection when verdict changes
    await r_store.update_idea_check("r1", "idea-1", check_status="done", verdict_status="close_match", verdict={**verdict, "status": "close_match"})
    async with factory() as db:
        got = await get_proposal_with_stale("r1", "idea-1", db=db, run_store=r_store, proposal_store=p_store)
    assert got["stale"] is True
    assert "verdict_status_changed" in got["stale_reasons"]

    # Fatal bad_key error
    class _BadProv:
        async def complete_ex(self, messages, **kwargs):
            raise ProviderAuthenticationError("401")

    async with factory() as db:
        with pytest.raises(ChatError) as bk_exc:
            await expand_idea("r1", "idea-1", db=db, provider_instance=_BadProv(), force=True, run_store=r_store, proposal_store=p_store, retriever=fake_ret)
    assert bk_exc.value.code == ChatErrorCode.bad_key

    await engine.dispose()
