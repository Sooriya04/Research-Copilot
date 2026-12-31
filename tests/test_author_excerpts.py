"""
tests/test_author_excerpts.py
Tests for deterministic author Limitations, Future Work, and Conclusion excerpt extraction
and wiring into ideation context, generator prompt, and verify_ideas.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.chat.budget import count_tokens
from src.core.database import Base
from src.core.models import LibraryPaperModel, PaperAliasModel, PaperChunkModel
from src.novelty.ideation.context import AnalysisCell, PaperAnalysisInput, build_ideation_context
from src.novelty.ideation.excerpts import (
    ChunkRow,
    extract_excerpts_from_chunks,
    get_author_excerpts,
)
from src.novelty.ideation.generator import IDEATION_SYSTEM_PROMPT
from src.novelty.ideation.verify import verify_ideas


def test_heading_styles_and_toc_references_ignored():
    chunks = [
        ChunkRow("p1", 1, 0, "Contents", "1 Introduction .... 1\n6 Limitations .... 8\n7 References .... 9"),
        ChunkRow(
            "p1", 2, 1, "Introduction",
            "We study small models. 1.1 Background 2\n2.1 Setup 3\n3.1 Method 4\n4.1 Results 5\n5.1 Conclusion 6",
        ),
        ChunkRow(
            "p1", 7, 2, "6 Limitations",
            "Our evaluation only covers English benchmarks and single-turn prompts across three datasets.",
        ),
        ChunkRow(
            "p1", 8, 3, "5.2 Future Work",
            "5.2 Future Work\nWe plan to extend this pipeline to multilingual reasoning and tool-use verification.",
        ),
        ChunkRow(
            "p1", 9, 4, "Discussion",
            "Conclusion and Limitations\nThis method reduces compute cost. However, latency remains sensitive to context length.\n"
            "References\n[1] Doe et al. 2024.",
        ),
    ]
    res = extract_excerpts_from_chunks(chunks)
    by_kind = {r["kind"]: r for r in res}
    assert by_kind["limitations"]["matched_by"] == "section_label"
    assert "English benchmarks" in by_kind["limitations"]["text"]
    assert by_kind["future_work"]["matched_by"] == "section_label"
    assert "multilingual reasoning" in by_kind["future_work"]["text"]
    assert by_kind["conclusion"]["matched_by"] == "heading_line"
    assert "References" not in by_kind["conclusion"]["text"]


def test_inline_heading_author_phrase_and_cross_page_overlap():
    overlap = "This overlap sentence appears at the end of page eight and start of page nine."
    chunks = [
        ChunkRow(
            "p2", 8, 0, "7.3 Experiments",
            "Table 4 shows accuracy.\n"
            "Limitations. We only tested models up to 2.4B parameters on synthetic math datasets. "
            + overlap,
        ),
        ChunkRow(
            "p2", 9, 1, "7.3 Experiments",
            overlap + " Furthermore, this paper does not evaluate quantized deployment on mobile NPUs.\n"
            "Acknowledgements\nWe thank the compute cluster team.",
        ),
        ChunkRow(
            "p2", 9, 2, "7.3 Experiments",
            "In summary, we leave adaptive quantization schedules to future work in follow-up studies.",
        ),
    ]
    res = extract_excerpts_from_chunks(chunks)
    by_kind = {r["kind"]: r for r in res}
    assert by_kind["limitations"]["matched_by"] == "inline_heading"
    assert "2.4B parameters" in by_kind["limitations"]["text"]
    assert "mobile NPUs" in by_kind["limitations"]["text"]
    assert by_kind["limitations"]["text"].count(overlap) == 1
    assert "Acknowledgements" not in by_kind["limitations"]["text"]
    assert by_kind["future_work"]["matched_by"] == "author_phrase"
    assert "adaptive quantization" in by_kind["future_work"]["text"]


def test_token_cap_priority_and_sentence_boundary():
    long_lim = " ".join(f"Limitation sentence number {i} describes a concrete failure mode." for i in range(60))
    long_con = " ".join(f"Conclusion sentence number {i} summarizes results." for i in range(40))
    chunks = [
        ChunkRow("p3", 5, 0, "8 Limitations", long_lim),
        ChunkRow("p3", 6, 1, "9 Conclusion", long_con),
    ]
    res = extract_excerpts_from_chunks(chunks, max_tokens=200)
    total_toks = sum(count_tokens(r["text"]) for r in res)
    assert total_toks <= 200
    assert res[0]["kind"] == "limitations"
    assert res[0]["text"].endswith(".")


def test_table_heading_page_number_strip_shortcomings_and_cross_kind_dedup():
    chunks = [
        ChunkRow(
            "p4", 12, 0, "7.3 Results",
            "| 8 | Conclusion |\n| :--- | :--- |\n"
            "| We introduced a compact architecture for clinical triage. | We introduced a compact architecture for clinical triage. |\n"
            "| Future directions include prospective hospital validation. | Future directions include prospective hospital validation. |\n"
            "7067",
        ),
        ChunkRow(
            "p4", 13, 1, "Shortcomings and Caveats",
            "Our cohort is limited to a single urban hospital. 12\n",
        ),
        ChunkRow(
            "p4", 13, 2, "Open Questions",
            "How calibration drifts across seasonal flu surges remains open.",
        ),
    ]
    res = extract_excerpts_from_chunks(chunks)
    by_kind = {r["kind"]: r for r in res}
    assert by_kind["limitations"]["matched_by"] == "section_label"
    assert "single urban hospital" in by_kind["limitations"]["text"]
    assert not by_kind["limitations"]["text"].endswith("12")
    assert by_kind["future_work"]["matched_by"] == "section_label"
    assert "seasonal flu" in by_kind["future_work"]["text"]
    assert by_kind["conclusion"]["matched_by"] == "heading_line"
    assert "compact architecture" in by_kind["conclusion"]["text"]
    assert "7067" not in by_kind["conclusion"]["text"]
    # Table duplicate column must only appear once
    assert by_kind["conclusion"]["text"].count("compact architecture") == 1


@pytest.mark.asyncio
async def test_id_resolution_via_aliases_and_verify_accepts_author_fields(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ex.db'}", echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with factory() as db:
        db.add(LibraryPaperModel(
            id="https://openalex.org/W123",
            title="Test SLM Paper",
            arxiv_id="2401.99999",
            doi="10.1000/test",
            origin="imported",
        ))
        db.add(PaperAliasModel(alias_kind="arxiv", alias_value="2401.99999", paper_id="https://openalex.org/W123"))
        db.add(PaperChunkModel(
            id="c1",
            paper_id="2401.99999",
            chunk_index=10,
            page_number=7,
            section="8 Limitations",
            content="A key limitation is that our distillation pipeline only handles English math problems.",
        ))
        await db.commit()

        ex = await get_author_excerpts("https://openalex.org/W123", db=db)
        assert len(ex) == 1
        assert ex[0]["kind"] == "limitations"
        assert ex[0]["page"] == 7

        # Missing paper returns empty list without inventing text
        empty = await get_author_excerpts("nonexistent-id", db=db)
        assert empty == []

    await engine.dispose()

    # Verify build_ideation_context & verify_ideas accept author_limitations
    p_in = PaperAnalysisInput(
        paper_id="2401.99999",
        paper_title="Test SLM Paper",
        paper_index=1,
        year=2024,
        evidence_level="full_text",
        cells={
            "limitations": AnalysisCell(
                paper_id="2401.99999", paper_title="Test SLM Paper", paper_index=1,
                field="limitations", summary="Short summary.", detail="Short detail.",
                evidence_level="full_text", verify_text="Short summary. Short detail.",
            ),
            "author_limitations": AnalysisCell(
                paper_id="2401.99999", paper_title="Test SLM Paper", paper_index=1,
                field="author_limitations",
                summary="[p.7] A key limitation is that our distillation pipeline only handles English math problems.",
                detail="",
                evidence_level="full_text",
                verify_text="A key limitation is that our distillation pipeline only handles English math problems.",
            ),
        },
    )
    ctx = build_ideation_context([p_in])
    assert "[author_limitations] [p.7] A key limitation is that" in ctx.prompt_text
    assert "author_limitations" in IDEATION_SYSTEM_PROMPT

    raw_ideas = [{
        "title": "Multilingual Math Distillation",
        "summary": "Extend CoT distillation beyond English math problems using parallel translations.",
        "problem": "Only handles English math.",
        "mechanism": "Translate CoT traces.",
        "setting": "MGSM benchmark.",
        "strategy": "gap_filling",
        "rationale": "Authors explicitly state English-only limitation.",
        "risk": "Translation errors.",
        "refs": [{"paper": "P1", "field": "author_limitations", "quote": "distillation pipeline only handles English math problems"}],
    }]
    kept, dropped, _ = verify_ideas(raw_ideas, ctx.cells_by_ref, count=2)
    assert len(kept) == 1 and not dropped
    assert kept[0].refs[0].field == "author_limitations"
    assert kept[0].refs[0].quote_verified is True
