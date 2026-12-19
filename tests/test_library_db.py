import uuid
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from src.core.database import migrate_workspace_saved_papers, set_sqlite_pragma
from src.core.models import Base, LibraryPaperModel, WorkspaceModel, WorkspacePaperModel


@pytest.fixture
async def async_session_factory(tmp_path):
    db_file = tmp_path / "library_db_test.db"
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_file}",
        connect_args={"timeout": 30.0},
    )
    event.listen(test_engine.sync_engine, "connect", set_sqlite_pragma)

    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    try:
        yield test_engine, factory
    finally:
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_library_paper_and_workspace_paper_models_indexes_and_relationships(async_session_factory):
    test_engine, factory = async_session_factory

    async with test_engine.connect() as conn:
        idx_rows = (await conn.execute(text("PRAGMA index_list('library_papers');"))).fetchall()
        idx_map = {row[1]: row[2] for row in idx_rows}
        assert idx_map.get("ix_library_papers_doi") == 1
        assert idx_map.get("ix_library_papers_arxiv_id") == 1

    async with factory() as session:
        ws1 = WorkspaceModel(id=str(uuid.uuid4()), title="Workspace 1")
        ws2 = WorkspaceModel(id=str(uuid.uuid4()), title="Workspace 2")
        paper = LibraryPaperModel(
            id="arxiv:1706.03762",
            title="Attention Is All You Need",
            authors_json=["Ashish Vaswani"],
            year=2017,
            doi="10.48550/arXiv.1706.03762",
            arxiv_id="1706.03762",
            origin="imported",
            is_saved=True,
            total_pages=15,
        )
        session.add_all([ws1, ws2, paper])
        await session.flush()

        session.add_all([
            WorkspacePaperModel(workspace_id=ws1.id, paper_id=paper.id),
            WorkspacePaperModel(workspace_id=ws2.id, paper_id=paper.id),
        ])
        await session.commit()

    async with factory() as session:
        loaded_paper = (
            await session.execute(
                select(LibraryPaperModel)
                .options(selectinload(LibraryPaperModel.workspace_links))
                .where(LibraryPaperModel.id == "arxiv:1706.03762")
            )
        ).scalar_one()
        assert len(loaded_paper.workspace_links) == 2
        assert {link.workspace_id for link in loaded_paper.workspace_links} == {ws1.id, ws2.id}


@pytest.mark.asyncio
async def test_library_doi_and_arxiv_uniqueness_allows_multiple_nulls(async_session_factory):
    _, factory = async_session_factory

    async with factory() as session:
        session.add_all([
            LibraryPaperModel(id="upload-1", title="Local 1", doi=None, arxiv_id=None, origin="uploaded"),
            LibraryPaperModel(id="upload-2", title="Local 2", doi=None, arxiv_id=None, origin="uploaded"),
            LibraryPaperModel(id="p-doi-1", title="DOI 1", doi="10.1000/xyz", arxiv_id="2401.0001"),
        ])
        await session.commit()

    async with factory() as session:
        session.add(LibraryPaperModel(id="p-doi-2", title="Dup DOI", doi="10.1000/xyz"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    async with factory() as session:
        session.add(LibraryPaperModel(id="p-arxiv-2", title="Dup arXiv", arxiv_id="2401.0001"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_workspace_paper_foreign_keys_and_cascades(async_session_factory):
    _, factory = async_session_factory

    # Invalid FK raises IntegrityError
    async with factory() as session:
        session.add(WorkspacePaperModel(workspace_id="missing-ws", paper_id="missing-paper"))
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    # Deleting workspace cascades to workspace_papers but keeps global LibraryPaperModel
    async with factory() as session:
        ws = WorkspaceModel(id=str(uuid.uuid4()), title="Cascade WS")
        paper = LibraryPaperModel(id="global-p1", title="Global Paper", origin="curated")
        session.add_all([ws, paper])
        await session.flush()
        session.add(WorkspacePaperModel(workspace_id=ws.id, paper_id=paper.id))
        await session.commit()

    async with factory() as session:
        ws_row = await session.get(WorkspaceModel, ws.id)
        await session.delete(ws_row)
        await session.commit()

    async with factory() as session:
        links = (await session.execute(select(WorkspacePaperModel))).scalars().all()
        assert links == []
        still_there = await session.get(LibraryPaperModel, "global-p1")
        assert still_there is not None

    # Deleting paper cascades to workspace_papers
    async with factory() as session:
        ws2 = WorkspaceModel(id=str(uuid.uuid4()), title="Keep WS")
        session.add(ws2)
        await session.flush()
        session.add(WorkspacePaperModel(workspace_id=ws2.id, paper_id="global-p1"))
        await session.commit()

    async with factory() as session:
        p_row = await session.get(LibraryPaperModel, "global-p1")
        await session.delete(p_row)
        await session.commit()

    async with factory() as session:
        links = (await session.execute(select(WorkspacePaperModel))).scalars().all()
        assert links == []


@pytest.mark.asyncio
async def test_migrate_workspace_saved_papers_deduplicates_and_is_idempotent(async_session_factory):
    _, factory = async_session_factory

    ws1_state = {
        "saved_papers": [
            {
                "id": "arxiv:2312.00752",
                "title": "Mamba: Linear-Time Sequence Modeling",
                "authors": ["Albert Gu", "Tri Dao"],
                "year": 2023,
                "arxiv_id": "2312.00752",
                "abstract": "Selective state space models.",
                "url": "https://arxiv.org/abs/2312.00752",
            },
            {
                "id": "upload-abc123",
                "title": "Local Notes PDF",
                "source": "upload",
                "total_pages": 8,
            },
        ],
        "extra_flag": True,
    }
    ws2_state = {
        "saved_papers": [
            {
                # Different id field or missing id, but same arxiv_id -> must deduplicate to same LibraryPaperModel
                "title": "Mamba: Linear-Time Sequence Modeling",
                "arxiv_id": "2312.00752",
                "doi": "10.48550/arXiv.2312.00752",
            }
        ]
    }

    async with factory() as session:
        ws1 = WorkspaceModel(id="ws-mig-1", title="SSM", state_json=ws1_state)
        ws2 = WorkspaceModel(id="ws-mig-2", title="Seq Modeling", state_json=ws2_state)
        session.add_all([ws1, ws2])
        await session.commit()

    # First migration run
    async with factory() as session:
        added_first = await migrate_workspace_saved_papers(session)
        assert added_first == 3

    # Second migration run -> strictly idempotent
    async with factory() as session:
        added_second = await migrate_workspace_saved_papers(session)
        assert added_second == 0

    async with factory() as session:
        papers = (await session.execute(select(LibraryPaperModel))).scalars().all()
        assert len(papers) == 2
        by_id = {p.id: p for p in papers}
        assert by_id["arxiv:2312.00752"].is_saved is True
        assert by_id["arxiv:2312.00752"].saved_at is not None
        assert by_id["arxiv:2312.00752"].doi == "10.48550/arXiv.2312.00752"
        assert by_id["upload-abc123"].origin == "uploaded"
        assert by_id["upload-abc123"].total_pages == 8

        links = (await session.execute(select(WorkspacePaperModel))).scalars().all()
        assert len(links) == 3

        # Verify state_json was NOT deleted or overwritten
        ws1_after = await session.get(WorkspaceModel, "ws-mig-1")
        ws2_after = await session.get(WorkspaceModel, "ws-mig-2")
        assert ws1_after.state_json == ws1_state
        assert ws2_after.state_json == ws2_state
