import uuid
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from src.core.database import set_sqlite_pragma
from src.core.models import Base, ChatMessageModel, ChatThreadModel, WorkspaceModel


@pytest.fixture
async def async_session_factory(tmp_path):
    db_file = tmp_path / "chat_threads_test.db"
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
async def test_sqlite_foreign_keys_pragma_enabled_on_every_connection(async_session_factory):
    test_engine, _ = async_session_factory
    for _ in range(2):
        async with test_engine.connect() as conn:
            fk_enabled = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar()
            assert int(fk_enabled) == 1


@pytest.mark.asyncio
async def test_model_creation_relationships_and_indexes(async_session_factory):
    test_engine, factory = async_session_factory

    async with test_engine.connect() as conn:
        idx_rows = (await conn.execute(text("PRAGMA index_list('chat_threads');"))).fetchall()
        idx_names = {row[1] for row in idx_rows}
        assert "ix_chat_threads_workspace_updated" in idx_names

        sql = (
            await conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='index' AND name='ix_chat_threads_workspace_updated';"
                )
            )
        ).scalar()
        assert sql is not None
        assert "workspace_id" in sql
        assert "updated_at DESC" in sql

    async with factory() as session:
        ws = WorkspaceModel(id=str(uuid.uuid4()), title="Test Workspace")
        thread = ChatThreadModel(
            workspace_id=ws.id,
            client_id="client-thread-1",
            title="Attention Mechanisms",
            paper_id="arxiv:1706.03762",
        )
        msg1 = ChatMessageModel(
            thread=thread,
            role="user",
            content="Summarize section 3.",
            paper_referenced="Attention Is All You Need",
            citations_json=[{"page": 3, "excerpt": "Scaled Dot-Product Attention"}],
            web_sources_json=[],
            mode="rag",
        )
        msg2 = ChatMessageModel(
            thread=thread,
            role="assistant",
            content="Section 3 introduces scaled dot-product and multi-head attention.",
            paper_referenced="Attention Is All You Need",
            citations_json=[{"page": 4, "excerpt": "Multi-Head Attention"}],
            web_sources_json=[{"url": "https://example.org", "title": "Ref"}],
            mode="rag",
        )
        session.add_all([ws, thread, msg1, msg2])
        await session.commit()

        loaded = (
            await session.execute(
                select(ChatThreadModel)
                .options(selectinload(ChatThreadModel.messages), selectinload(ChatThreadModel.workspace))
                .where(ChatThreadModel.id == thread.id)
            )
        ).scalar_one()

        assert uuid.UUID(loaded.id)
        assert loaded.workspace.id == ws.id
        assert loaded.paper_id == "arxiv:1706.03762"
        assert [m.role for m in loaded.messages] == ["user", "assistant"]
        assert loaded.messages[0].id < loaded.messages[1].id
        assert loaded.messages[1].web_sources_json[0]["url"] == "https://example.org"


@pytest.mark.asyncio
async def test_foreign_key_enforcement(async_session_factory):
    _, factory = async_session_factory

    async with factory() as session:
        bad_thread = ChatThreadModel(workspace_id="non-existent-workspace", title="Orphan")
        session.add(bad_thread)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

    async with factory() as session:
        bad_msg = ChatMessageModel(thread_id="non-existent-thread", role="user", content="Hi")
        session.add(bad_msg)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_deleting_workspace_cascades_to_threads_and_messages(async_session_factory):
    _, factory = async_session_factory

    async with factory() as session:
        ws = WorkspaceModel(id=str(uuid.uuid4()), title="Cascade Workspace")
        thread = ChatThreadModel(workspace_id=ws.id, title="Thread 1")
        msg = ChatMessageModel(thread=thread, role="user", content="Hello")
        session.add_all([ws, thread, msg])
        await session.commit()
        ws_id, thread_id = ws.id, thread.id

    async with factory() as session:
        await session.execute(text("DELETE FROM workspaces WHERE id = :ws_id"), {"ws_id": ws_id})
        await session.commit()

    async with factory() as session:
        threads = (
            await session.execute(select(ChatThreadModel).where(ChatThreadModel.id == thread_id))
        ).scalars().all()
        msgs = (
            await session.execute(select(ChatMessageModel).where(ChatMessageModel.thread_id == thread_id))
        ).scalars().all()
        assert threads == []
        assert msgs == []


@pytest.mark.asyncio
async def test_deleting_thread_cascades_to_messages(async_session_factory):
    _, factory = async_session_factory

    async with factory() as session:
        thread = ChatThreadModel(workspace_id=None, title="Global Thread")
        msg1 = ChatMessageModel(thread=thread, role="user", content="Q1")
        msg2 = ChatMessageModel(thread=thread, role="assistant", content="A1")
        session.add_all([thread, msg1, msg2])
        await session.commit()
        thread_id = thread.id

    async with factory() as session:
        await session.execute(text("DELETE FROM chat_threads WHERE id = :tid"), {"tid": thread_id})
        await session.commit()

    async with factory() as session:
        msgs = (
            await session.execute(select(ChatMessageModel).where(ChatMessageModel.thread_id == thread_id))
        ).scalars().all()
        assert msgs == []


@pytest.mark.asyncio
async def test_client_id_uniqueness_and_multiple_nulls(async_session_factory):
    _, factory = async_session_factory

    async with factory() as session:
        t_null_1 = ChatThreadModel(client_id=None, title="Null 1")
        t_null_2 = ChatThreadModel(client_id=None, title="Null 2")
        t_unique = ChatThreadModel(client_id="dup-client-id", title="First")
        session.add_all([t_null_1, t_null_2, t_unique])
        await session.commit()

    async with factory() as session:
        t_dup = ChatThreadModel(client_id="dup-client-id", title="Duplicate")
        session.add(t_dup)
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()
