import uuid
from datetime import datetime, timedelta, timezone
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, ChatMessageModel, ChatThreadModel, WorkspaceModel


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "chat_threads_api_test.db"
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

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_create_and_list_threads_global_and_workspace_sorted_paginated(client_and_db):
    client, factory = client_and_db

    ws_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(WorkspaceModel(id=ws_id, title="Connectomics"))
        await session.commit()

    # Create global threads and workspace threads
    r1 = await client.post("/api/v1/chat/threads", json={})
    assert r1.status_code == 201
    g1 = r1.json()
    assert g1["title"] == "New Chat"
    assert g1["workspace_id"] is None

    r2 = await client.post(
        "/api/v1/chat/threads",
        json={"title": "Global Second", "paper_id": "arxiv:2401.00001", "client_id": "cid-g2"},
    )
    assert r2.status_code == 201
    g2 = r2.json()
    assert g2["client_id"] == "cid-g2"
    assert g2["paper_id"] == "arxiv:2401.00001"

    r3 = await client.post(
        "/api/v1/chat/threads",
        json={"title": "Workspace Thread", "workspace_id": ws_id},
    )
    assert r3.status_code == 201
    assert r3.json()["workspace_id"] == ws_id

    # Set deterministic updated_at order on global threads
    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
    async with factory() as session:
        m1 = await session.get(ChatThreadModel, g1["id"])
        m2 = await session.get(ChatThreadModel, g2["id"])
        m1.updated_at = t0
        m2.updated_at = t0 + timedelta(minutes=5)
        await session.commit()

    # Omitted workspace_id -> global threads only, sorted updated_at DESC
    list_global = await client.get("/api/v1/chat/threads")
    assert list_global.status_code == 200
    data = list_global.json()
    assert data["total"] == 2
    assert [t["id"] for t in data["threads"]] == [g2["id"], g1["id"]]

    # Empty workspace_id query param -> also global threads
    list_empty_ws = await client.get("/api/v1/chat/threads", params={"workspace_id": ""})
    assert list_empty_ws.status_code == 200
    assert list_empty_ws.json()["total"] == 2

    # Pagination on global threads
    page1 = await client.get("/api/v1/chat/threads", params={"limit": 1, "offset": 0})
    page2 = await client.get("/api/v1/chat/threads", params={"limit": 1, "offset": 1})
    assert page1.status_code == 200 and page2.status_code == 200
    assert [t["id"] for t in page1.json()["threads"]] == [g2["id"]]
    assert [t["id"] for t in page2.json()["threads"]] == [g1["id"]]
    assert page1.json()["total"] == 2

    # Workspace-scoped listing
    list_ws = await client.get("/api/v1/chat/threads", params={"workspace_id": ws_id})
    assert list_ws.status_code == 200
    assert list_ws.json()["total"] == 1
    assert list_ws.json()["threads"][0]["title"] == "Workspace Thread"


@pytest.mark.asyncio
async def test_threads_validation_and_error_cases(client_and_db):
    client, _ = client_and_db

    # Invalid pagination params -> 422
    assert (await client.get("/api/v1/chat/threads", params={"limit": 0})).status_code == 422
    assert (await client.get("/api/v1/chat/threads", params={"limit": 201})).status_code == 422
    assert (await client.get("/api/v1/chat/threads", params={"offset": -1})).status_code == 422

    # Create with blank title -> 422
    assert (await client.post("/api/v1/chat/threads", json={"title": "   "})).status_code == 422

    # Create with non-existent workspace -> 404
    assert (
        await client.post("/api/v1/chat/threads", json={"title": "Orphan", "workspace_id": "missing-ws"})
    ).status_code == 404

    # Duplicate client_id -> 409
    assert (
        await client.post("/api/v1/chat/threads", json={"title": "First", "client_id": "dup-cid"})
    ).status_code == 201
    assert (
        await client.post("/api/v1/chat/threads", json={"title": "Second", "client_id": "dup-cid"})
    ).status_code == 409


@pytest.mark.asyncio
async def test_rename_and_delete_thread_with_cascade(client_and_db):
    client, factory = client_and_db

    created = (await client.post("/api/v1/chat/threads", json={"title": "Initial Title"})).json()
    tid = created["id"]

    # Seed a message to verify cascade delete
    async with factory() as session:
        session.add(ChatMessageModel(thread_id=tid, role="user", content="Hello"))
        await session.commit()

    # Rename
    renamed = await client.patch(f"/api/v1/chat/threads/{tid}", json={"title": "Renamed Title"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Renamed Title"

    # Rename invalid / missing -> 422 / 404
    assert (await client.patch(f"/api/v1/chat/threads/{tid}", json={"title": "  "})).status_code == 422
    assert (await client.patch("/api/v1/chat/threads/missing-id", json={"title": "Nope"})).status_code == 404

    # Delete
    deleted = await client.delete(f"/api/v1/chat/threads/{tid}")
    assert deleted.status_code == 200
    assert deleted.json()["status"] == "deleted"

    # Deleting again -> 404
    assert (await client.delete(f"/api/v1/chat/threads/{tid}")).status_code == 404

    # Messages cascaded
    async with factory() as session:
        remaining = (
            await session.execute(select(ChatMessageModel).where(ChatMessageModel.thread_id == tid))
        ).scalars().all()
        assert remaining == []


@pytest.mark.asyncio
async def test_get_thread_messages_cursor_pagination_oldest_to_newest(client_and_db):
    client, factory = client_and_db

    tid = (await client.post("/api/v1/chat/threads", json={"title": "Paged Messages"})).json()["id"]

    async with factory() as session:
        for i in range(1, 6):
            session.add(
                ChatMessageModel(
                    thread_id=tid,
                    role="user" if i % 2 else "assistant",
                    content=f"msg-{i}",
                    citations_json=[{"page": i}],
                    web_sources_json=[],
                    mode="paper",
                )
            )
        await session.commit()

    # Page 1 (latest 2): should be [msg-4, msg-5] oldest-to-newest
    p1 = await client.get(f"/api/v1/chat/threads/{tid}/messages", params={"limit": 2})
    assert p1.status_code == 200
    d1 = p1.json()
    assert [m["content"] for m in d1["messages"]] == ["msg-4", "msg-5"]
    assert d1["has_more"] is True
    assert d1["next_before_id"] == d1["messages"][0]["id"]

    # Page 2 using before_id: should be [msg-2, msg-3]
    p2 = await client.get(
        f"/api/v1/chat/threads/{tid}/messages",
        params={"limit": 2, "before_id": d1["next_before_id"]},
    )
    assert p2.status_code == 200
    d2 = p2.json()
    assert [m["content"] for m in d2["messages"]] == ["msg-2", "msg-3"]
    assert d2["has_more"] is True

    # Page 3: should be [msg-1], has_more=False
    p3 = await client.get(
        f"/api/v1/chat/threads/{tid}/messages",
        params={"limit": 2, "before_id": d2["next_before_id"]},
    )
    assert p3.status_code == 200
    d3 = p3.json()
    assert [m["content"] for m in d3["messages"]] == ["msg-1"]
    assert d3["has_more"] is False
    assert d3["next_before_id"] is None

    # Missing thread & invalid params
    assert (await client.get("/api/v1/chat/threads/missing/messages")).status_code == 404
    assert (await client.get(f"/api/v1/chat/threads/{tid}/messages", params={"limit": 0})).status_code == 422
    assert (await client.get(f"/api/v1/chat/threads/{tid}/messages", params={"before_id": 0})).status_code == 422


@pytest.mark.asyncio
async def test_import_legacy_threads_deduplication_and_validation(client_and_db):
    client, factory = client_and_db

    ws_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(WorkspaceModel(id=ws_id, title="Imported Workspace"))
        await session.commit()

    legacy_payload = {
        "workspace_id": ws_id,
        "threads": [
            {
                "id": "thread-1700000001-a1b2",
                "title": "Legacy Thread 1",
                "createdAt": "2026-12-18T10:00:00Z",
                "updatedAt": "2026-12-18T10:05:00Z",
                "messages": [
                    {
                        "id": "m1",
                        "role": "user",
                        "content": "Explain Hebbian updates",
                        "timestamp": "2026-12-18T10:00:00Z",
                    },
                    {
                        "id": "m2",
                        "role": "assistant",
                        "content": "Hebbian plasticity updates weights locally.",
                        "paper_referenced": "CCNN Paper",
                        "citations": [{"page": 2, "excerpt": "local rule"}],
                        "web_sources": [{"title": "Ref", "url": "https://example.com"}],
                        "mode": "paper",
                        "timestamp": "2026-12-18T10:05:00Z",
                    },
                ],
            },
            {
                "id": "thread-1700000002-c3d4",
                "title": "Legacy Thread 2",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        ],
    }

    first = await client.post("/api/v1/chat/threads/import", json=legacy_payload)
    assert first.status_code == 200
    first_data = first.json()
    assert first_data["imported_count"] == 2
    assert first_data["skipped_count"] == 0
    assert {t["client_id"] for t in first_data["imported"]} == {
        "thread-1700000001-a1b2",
        "thread-1700000002-c3d4",
    }

    # Verify messages were persisted
    t1_id = next(t["id"] for t in first_data["imported"] if t["client_id"] == "thread-1700000001-a1b2")
    msgs = (await client.get(f"/api/v1/chat/threads/{t1_id}/messages")).json()["messages"]
    assert len(msgs) == 2
    assert msgs[1]["paper_referenced"] == "CCNN Paper"
    assert msgs[1]["citations"] == [{"page": 2, "excerpt": "local rule"}]

    # Repeated import + in-batch duplicate -> skips already-imported and duplicate
    second_payload = {
        "workspace_id": ws_id,
        "threads": [
            legacy_payload["threads"][0],
            {"id": "thread-1700000003-e5f6", "title": "New One", "messages": []},
            {"id": "thread-1700000003-e5f6", "title": "Dup In Batch", "messages": []},
        ],
    }
    second = await client.post("/api/v1/chat/threads/import", json=second_payload)
    assert second.status_code == 200
    second_data = second.json()
    assert second_data["imported_count"] == 1
    assert second_data["skipped_count"] == 2
    assert second_data["skipped_client_ids"] == [
        "thread-1700000001-a1b2",
        "thread-1700000003-e5f6",
    ]

    # Invalid import payloads -> 422 / 404
    missing_cid = await client.post(
        "/api/v1/chat/threads/import",
        json={"threads": [{"title": "No ID", "messages": []}]},
    )
    assert missing_cid.status_code == 422

    empty_role = await client.post(
        "/api/v1/chat/threads/import",
        json={"threads": [{"id": "cid-bad-role", "messages": [{"role": "   ", "content": "x"}]}]},
    )
    assert empty_role.status_code == 422

    missing_ws = await client.post(
        "/api/v1/chat/threads/import",
        json={"workspace_id": "nonexistent-ws", "threads": [{"id": "cid-orphan", "messages": []}]},
    )
    assert missing_ws.status_code == 404

    # Per-thread missing workspace_id (e.g. deleted workspace in legacy localStorage) re-homes to global (None)
    rehomed = await client.post(
        "/api/v1/chat/threads/import",
        json={
            "threads": [
                {
                    "id": "cid-stale-ws",
                    "workspace_id": "ws-deleted-legacy",
                    "title": "Orphaned Legacy",
                    "messages": [{"role": "user", "content": "Hello"}],
                }
            ]
        },
    )
    assert rehomed.status_code == 200
    rehomed_data = rehomed.json()
    assert rehomed_data["imported_count"] == 1
    assert rehomed_data["imported"][0]["workspace_id"] is None
