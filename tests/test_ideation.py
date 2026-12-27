"""Offline unit tests for src/novelty/ideation/ (Task 3 of 8)."""

import json
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.core.database import Base
from src.core.llm_limiter import reset_provider_limiters
from src.core.models import PaperAnalysisModel, PaperChunkModel, PaperDocumentModel
from src.novelty.ideation import (
    AnalysisCell,
    PaperAnalysisInput,
    build_ideation_context,
    generate_ideas,
    make_idea_id,
    verify_ideas,
)
from src.providers.base import Usage


@pytest.fixture(autouse=True)
def _reset():
    reset_provider_limiters()
    yield
    reset_provider_limiters()


def test_context_compression_levels_and_max_papers(monkeypatch):
    # Level 1 fits on 32K window
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "32768")
    p_small = PaperAnalysisInput(
        paper_id="p1", paper_title="Small", paper_index=1, evidence_level="full_text",
        cells={
            "limitations": AnalysisCell(
                paper_id="p1", paper_title="Small", paper_index=1, field="limitations",
                summary="High memory cost.", detail="Uses quadratic attention [p.4 · Method].",
                evidence_level="full_text", verify_text="High memory cost. Uses quadratic attention.",
            )
        },
    )
    ctx1 = build_ideation_context([p_small], provider_id="agy", model_name="m")
    assert ctx1.level == 1
    assert "[p.4 · Method]" in ctx1.prompt_text
    assert ctx1.warnings == []

    # Huge single-cell detail on 4K window compresses to level 2 (details truncated to 60 words)
    monkeypatch.setenv("CHAT_CONTEXT_WINDOW_OVERRIDE", "4096")
    big_detail = " ".join(["token"] * 2500)
    p_big = PaperAnalysisInput(
        paper_id="p1", paper_title="Big", paper_index=1, evidence_level="full_text",
        cells={
            "results": AnalysisCell(
                paper_id="p1", paper_title="Big", paper_index=1, field="results",
                summary="92% accuracy.", detail=big_detail,
                evidence_level="full_text", verify_text=big_detail,
            )
        },
    )
    ctx2 = build_ideation_context([p_big], provider_id="ollama", model_name="small")
    assert ctx2.level == 2
    assert len(ctx2.warnings) == 1

    # > 8 papers raises ValueError
    with pytest.raises(ValueError):
        build_ideation_context([p_small] * 9, provider_id="agy", model_name="m")


def test_verify_ideas_quotes_drops_and_evidence_level():
    c_full = AnalysisCell(
        paper_id="p1", paper_title="Paper 1", paper_index=1, field="limitations",
        summary="Quadratic memory bottleneck.", detail="Attention scales quadratically with length.",
        evidence_level="full_text", verify_text="Quadratic memory bottleneck. Attention scales quadratically with length.",
    )
    c_abs = AnalysisCell(
        paper_id="p2", paper_title="Paper 2", paper_index=2, field="algorithms",
        summary="Linear state-space layer.", detail="Constant memory recurrence.",
        evidence_level="abstract_only", verify_text="Linear state-space layer. Constant memory recurrence.",
    )
    cells = {(1, "limitations"): c_full, (2, "algorithms"): c_abs}

    raw = [
        {
            "title": "Hybrid State-Space Attention",
            "summary": "Combines P1 and P2.",
            "problem": "Quadratic memory",
            "mechanism": "Constant memory recurrence",
            "setting": "Long context",
            "strategy": "combination",
            "rationale": "P1 cites memory bottleneck and P2 has linear recurrence.",
            "risk": "Training instability.",
            "refs": [
                {"paper": "P1", "field": "limitations", "quote": "attention scales quadratically"},
                {"paper": "P2", "field": "algorithms", "quote": "fabricated quote here"},
            ],
        },
        {
            "title": "Ungrounded Idea",
            "summary": "No real refs.",
            "refs": [{"paper": "P99", "field": "results", "quote": "nope"}],
        },
    ]

    cards, dropped = verify_ideas(raw, cells)
    assert len(cards) == 1
    assert len(dropped) == 1 and dropped[0].reason == "no_valid_refs"
    card = cards[0]
    assert card.evidence_level == "abstract_only"  # weakest across refs
    assert card.refs[0].quote_verified is True
    assert card.refs[1].quote_verified is False and card.refs[1].quote is None
    assert card.id == make_idea_id("Hybrid State-Space Attention", ["p1:limitations", "p2:algorithms"])
    ii = card.to_idea_input()
    assert ii.id == card.id and ii.title == card.title


@pytest.mark.asyncio
async def test_generate_ideas_end_to_end_single_llm_call(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'idea.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(PaperDocumentModel(id="p1", title="Paper One", abstract="Abs 1"))
        db.add(PaperChunkModel(id="p1_c0", paper_id="p1", chunk_index=0, content="Body", page_number=1, token_count=1))
        db.add(PaperAnalysisModel(
            paper_id="p1", field="limitations", status="done",
            summary="Fails under long sequences.",
            detail="- Latency spikes past 32k tokens [p.1 · Limitations].",
            evidence_level="full_text",
        ))
        db.add(PaperAnalysisModel(
            paper_id="p1", field="results", status="done",
            summary="Not stated in the paper.",
            detail="Not stated in the paper.",
            evidence_level="full_text",
        ))
        await db.commit()

    calls = 0

    class _FakeProv:
        async def complete_ex(self, messages, **kwargs):
            nonlocal calls
            calls += 1
            assert kwargs.get("temperature") == 0.7
            assert kwargs.get("max_tokens") == 2500
            assert "Not stated in the paper." not in messages[-1].content
            return json.dumps({
                "ideas": [{
                    "title": "Chunked Linear Attention for 128k Context",
                    "summary": "Reduce latency spikes past 32k tokens.",
                    "problem": "Latency spikes",
                    "mechanism": "Chunked linear attention",
                    "setting": "128k tokens",
                    "strategy": "gap_filling",
                    "rationale": "Addresses limitation noted in P1.",
                    "risk": "Recall loss.",
                    "refs": [{"paper": "P1", "field": "limitations", "quote": "latency spikes past 32k tokens"}],
                }]
            }), Usage(prompt_tokens=100, completion_tokens=80)

    async with factory() as db:
        res = await generate_ideas(db, ["p1"], provider_instance=_FakeProv(), provider="groq", model="m")

    assert calls == 1
    assert len(res.ideas) == 1
    assert res.ideas[0].refs[0].quote_verified is True
    assert res.timings["llm_calls"] == 1
    await engine.dispose()
