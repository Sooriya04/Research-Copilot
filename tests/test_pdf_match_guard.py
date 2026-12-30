"""
tests/test_pdf_match_guard.py
Tests for:
1. AccessResolver strict arXiv title fallback (no prefix/substring false positives).
2. PDF page-1/2 content match guard in acquire_pdf / verify_pdf_matches_paper.
3. scripts/cleanup_mismatched_pdfs.py dry-run and live cleanup.
"""

import json
import sqlite3
from pathlib import Path

import fitz
import pytest

from scripts.cleanup_mismatched_pdfs import cleanup_database
from src.engines.access_resolver import AccessResolver, Author, Paper
from src.ingest.pdf_source import acquire_pdf, verify_pdf_matches_paper
from src.ingest.safe_fetch import IngestError
from src.papers.identity import ResolvedPaper


def _make_pdf_bytes(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def _resolved_rise_of_slms() -> ResolvedPaper:
    return ResolvedPaper(
        requested_id="https://openalex.org/W4407782026",
        canonical_id="10.1109/mis.2024.3517792",
        title="The Rise of Small Language Models",
        authors=["Qin Zhang", "Ziqi Liu", "Shirui Pan"],
        doi="10.1109/mis.2024.3517792",
        pdf_url="https://example.org/wrong.pdf",
    )


@pytest.mark.asyncio
async def test_access_resolver_rejects_prefix_title_collision(monkeypatch):
    resolver = AccessResolver()
    target = Paper(
        id="W4407782026",
        title="The Rise of Small Language Models",
        authors=[Author(name="Qin Zhang"), Author(name="Ziqi Liu"), Author(name="Shirui Pan")],
        doi="10.1109/mis.2024.3517792",
        primary_source="openalex",
    )

    async def fake_search_arxiv(query: str, limit: int = 3):
        return [
            Paper(
                id="2504.17119v2",
                title="The Rise of Small Language Models in Healthcare: A Comprehensive Survey",
                authors=[Author(name="Muskan Garg"), Author(name="Shaina Raza"), Author(name="Xingyi Liu")],
                arxiv_id="2504.17119v2",
                pdf_url="https://arxiv.org/pdf/2504.17119v2.pdf",
                primary_source="arxiv",
            )
        ]

    class _DummyResp:
        status_code = 404
        def json(self): return {}

    async def fake_get(*args, **kwargs):
        return _DummyResp()

    async def fake_search_openalex(*args, **kwargs):
        return [target]

    monkeypatch.setattr(resolver, "search_arxiv", fake_search_arxiv)
    monkeypatch.setattr(resolver.client, "get", fake_get)
    monkeypatch.setattr(resolver, "search_openalex", fake_search_openalex)

    res = await resolver.resolve_identifier("The Rise of Small Language Models")
    await resolver.aclose()
    assert res.paper.arxiv_id is None
    assert "2504.17119" not in (res.paper.pdf_url or "")


@pytest.mark.asyncio
async def test_access_resolver_accepts_exact_title_match(monkeypatch):
    resolver = AccessResolver()
    target = Paper(
        id="W4394709684",
        title="MiniCPM: Unveiling the Potential of Small Language Models",
        authors=[Author(name="Shengding Hu"), Author(name="Xu Han")],
        doi="10.52202/087200-0249",
        primary_source="openalex",
    )

    async def fake_search_arxiv(query: str, limit: int = 3):
        return [
            Paper(
                id="2404.06395",
                title="MiniCPM: Unveiling the Potential of Small Language Models",
                authors=[Author(name="Shengding Hu"), Author(name="Xu Han")],
                arxiv_id="2404.06395",
                pdf_url="https://arxiv.org/pdf/2404.06395.pdf",
                primary_source="arxiv",
            )
        ]

    class _DummyResp:
        status_code = 404
        def json(self): return {}

    async def fake_get(*args, **kwargs):
        return _DummyResp()

    async def fake_search_openalex(*args, **kwargs):
        return [target]

    monkeypatch.setattr(resolver, "search_arxiv", fake_search_arxiv)
    monkeypatch.setattr(resolver.client, "get", fake_get)
    monkeypatch.setattr(resolver, "search_openalex", fake_search_openalex)

    res = await resolver.resolve_identifier("MiniCPM: Unveiling the Potential of Small Language Models")
    await resolver.aclose()
    assert res.paper.arxiv_id == "2404.06395"
    assert res.paper.pdf_url == "https://arxiv.org/pdf/2404.06395.pdf"


def test_verify_pdf_matches_paper_accepts_matching_and_rejects_mismatched():
    resolved = _resolved_rise_of_slms()

    good_pdf = _make_pdf_bytes(
        "The Rise of Small Language Models\n"
        "Qin Zhang, Ziqi Liu, Shirui Pan\n"
        "IEEE Intelligent Systems 2025. Abstract: Large language models..."
    )
    verify_pdf_matches_paper(good_pdf, resolved)  # should not raise

    healthcare_pdf = _make_pdf_bytes(
        "The Rise of Small Language Models in Healthcare: A Comprehensive Survey\n"
        "MUSKAN GARG, SHAINA RAZA, SHEBUTI RAYANA, XINGYI LIU, SUNGHWAN SOHN\n"
        "Despite substantial progress in healthcare applications..."
    )
    with pytest.raises(IngestError) as exc_info:
        verify_pdf_matches_paper(healthcare_pdf, resolved)
    assert exc_info.value.code == "pdf_title_mismatch"

    unrelated_pdf = _make_pdf_bytes(
        "Quantum Entanglement in Topological Insulators\n"
        "Alice Smith, Bob Jones\n"
        "We study condensed matter systems at low temperatures..."
    )
    with pytest.raises(IngestError) as exc_info2:
        verify_pdf_matches_paper(unrelated_pdf, resolved)
    assert exc_info2.value.code == "pdf_title_mismatch"


@pytest.mark.asyncio
async def test_acquire_pdf_does_not_cache_mismatched_pdf(tmp_path: Path):
    resolved = _resolved_rise_of_slms()
    wrong_bytes = _make_pdf_bytes(
        "The Rise of Small Language Models in Healthcare: A Comprehensive Survey\n"
        "MUSKAN GARG, XINGYI LIU\n"
        "Healthcare NLP survey..."
    )

    async def fake_fetcher(url: str):
        return wrong_bytes, url

    with pytest.raises(IngestError) as exc_info:
        await acquire_pdf(resolved, db=None, fetcher=fake_fetcher, pdfs_dir=tmp_path)
    assert exc_info.value.code == "pdf_title_mismatch"
    assert list(tmp_path.glob("*.pdf")) == []


def test_cleanup_mismatched_pdfs_dry_run_and_live(tmp_path: Path):
    db_path = tmp_path / "test.db"
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE papers (id TEXT PRIMARY KEY, title TEXT, authors_json TEXT);
        CREATE TABLE chunks (id TEXT PRIMARY KEY, paper_id TEXT, chunk_index INTEGER, content TEXT);
        CREATE TABLE paper_bm25 (paper_id TEXT PRIMARY KEY, body TEXT);
        CREATE TABLE paper_ingestions (paper_id TEXT PRIMARY KEY, status TEXT);
        CREATE TABLE paper_analyses (id TEXT PRIMARY KEY, paper_id TEXT, field TEXT);
        """
    )
    con.execute(
        "INSERT INTO papers VALUES (?, ?, ?)",
        ("10.1109/mis.2024.3517792", "The Rise of Small Language Models", json.dumps(["Qin Zhang", "Ziqi Liu", "Shirui Pan"])),
    )
    con.execute(
        "INSERT INTO chunks VALUES (?, ?, ?, ?)",
        ("c1", "10.1109/mis.2024.3517792", 0, "The Rise of Small Language Models in Healthcare: A Comprehensive Survey MUSKAN GARG, XINGYI LIU"),
    )
    con.execute("INSERT INTO paper_bm25 VALUES (?, ?)", ("10.1109/mis.2024.3517792", "healthcare"))
    con.execute("INSERT INTO paper_ingestions VALUES (?, ?)", ("10.1109/mis.2024.3517792", "ready"))
    con.execute("INSERT INTO paper_analyses VALUES (?, ?, ?)", ("a1", "10.1109/mis.2024.3517792", "novelty"))

    con.execute(
        "INSERT INTO papers VALUES (?, ?, ?)",
        ("2401.02385", "TinyLlama: An Open-Source Small Language Model", json.dumps(["Peiyuan Zhang", "Wei Lu"])),
    )
    con.execute(
        "INSERT INTO chunks VALUES (?, ?, ?, ?)",
        ("c2", "2401.02385", 0, "TinyLlama: An Open-Source Small Language Model\nPeiyuan Zhang, Wei Lu"),
    )
    con.execute("INSERT INTO paper_ingestions VALUES (?, ?)", ("2401.02385", "ready"))
    con.commit()
    con.close()

    dry = cleanup_database(db_path, dry_run=True)
    assert dry["mismatched_papers"] == 1

    live = cleanup_database(db_path, dry_run=False)
    assert live == {"mismatched_papers": 1, "chunks_deleted": 1, "analyses_deleted": 1, "ingestions_deleted": 1}

    con2 = sqlite3.connect(str(db_path))
    remaining = [r[0] for r in con2.execute("SELECT id FROM papers").fetchall()]
    con2.close()
    assert remaining == ["2401.02385"]
