import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.app import app
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, LibraryPaperModel, WorkspaceModel, WorkspacePaperModel


@pytest.fixture
async def client_and_db(tmp_path):
    db_file = tmp_path / "library_api_test.db"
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
async def test_post_upsert_deduplication_and_metadata_merge(client_and_db):
    client, factory = client_and_db

    ws_id = str(uuid.uuid4())
    async with factory() as session:
        session.add(WorkspaceModel(id=ws_id, title="SSM"))
        await session.commit()

    # Create paper with partial metadata
    r1 = await client.post(
        "/api/v1/library/papers",
        json={
            "id": "arxiv:2312.00752",
            "title": "Mamba: Linear-Time Sequence Modeling",
            "authors": ["Albert Gu"],
            "year": 2023,
            "arxiv_id": "2312.00752",
            "origin": "imported",
            "is_saved": True,
            "workspace_id": ws_id,
        },
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["id"] == "arxiv:2312.00752"
    assert d1["is_saved"] is True
    assert d1["saved_at"] is not None
    assert d1["workspace_ids"] == [ws_id]

    # Duplicate import by arxiv_id (no id) -> merges missing doi/abstract/pdf_url, preserves year/title/authors
    r2 = await client.post(
        "/api/v1/library/papers",
        json={
            "title": "Different Incoming Title",
            "arxiv_id": "2312.00752",
            "doi": "10.48550/arXiv.2312.00752",
            "abstract": "Selective state space models.",
            "pdf_url": "https://arxiv.org/pdf/2312.00752.pdf",
        },
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["id"] == "arxiv:2312.00752"
    assert d2["title"] == "Mamba: Linear-Time Sequence Modeling"
    assert d2["authors"] == ["Albert Gu"]
    assert d2["year"] == 2023
    assert d2["doi"] == "10.48550/arXiv.2312.00752"
    assert d2["abstract"] == "Selective state space models."
    assert d2["pdf_url"] == "https://arxiv.org/pdf/2312.00752.pdf"

    # Duplicate import by doi -> still single row
    r3 = await client.post(
        "/api/v1/library/papers",
        json={
            "doi": "10.48550/arXiv.2312.00752",
            "url": "https://arxiv.org/abs/2312.00752",
        },
    )
    assert r3.status_code == 200
    assert r3.json()["id"] == "arxiv:2312.00752"
    assert r3.json()["url"] == "https://arxiv.org/abs/2312.00752"

    async with factory() as session:
        all_papers = (await session.execute(select(LibraryPaperModel))).scalars().all()
        assert len(all_papers) == 1


@pytest.mark.asyncio
async def test_get_library_papers_filtering_and_pagination(client_and_db):
    client, factory = client_and_db

    ws1, ws2 = str(uuid.uuid4()), str(uuid.uuid4())
    async with factory() as session:
        session.add_all([WorkspaceModel(id=ws1, title="WS1"), WorkspaceModel(id=ws2, title="WS2")])
        await session.commit()

    await client.post(
        "/api/v1/library/papers",
        json={
            "id": "p-1",
            "title": "Connectome Graph Transformer",
            "authors": ["Sooriya"],
            "origin": "curated",
            "is_saved": True,
            "workspace_id": ws1,
        },
    )
    await client.post(
        "/api/v1/library/papers",
        json={
            "id": "upload-2",
            "title": "Local Lab Notes",
            "authors": ["Barbara Vane"],
            "origin": "uploaded",
            "is_saved": False,
            "workspace_id": ws2,
        },
    )
    await client.post(
        "/api/v1/library/papers",
        json={
            "id": "p-3",
            "title": "Hebbian Plasticity in Flies",
            "authors": ["Janelia Team"],
            "origin": "imported",
            "is_saved": True,
            "workspace_id": ws1,
        },
    )

    # Filter by origin
    res_origin = await client.get("/api/v1/library/papers", params={"origin": "uploaded"})
    assert res_origin.status_code == 200
    assert [p["id"] for p in res_origin.json()["papers"]] == ["upload-2"]

    # Filter by saved status
    res_saved = await client.get("/api/v1/library/papers", params={"saved": "true"})
    assert res_saved.status_code == 200
    assert res_saved.json()["total"] == 2

    # Filter by workspace_id
    res_ws = await client.get("/api/v1/library/papers", params={"workspace_id": ws1})
    assert res_ws.status_code == 200
    assert res_ws.json()["total"] == 2
    assert {p["id"] for p in res_ws.json()["papers"]} == {"p-1", "p-3"}

    # Search query q (matches title or authors)
    res_q = await client.get("/api/v1/library/papers", params={"q": "Barbara"})
    assert res_q.status_code == 200
    assert [p["id"] for p in res_q.json()["papers"]] == ["upload-2"]

    # Pagination
    p1 = await client.get("/api/v1/library/papers", params={"limit": 2, "offset": 0})
    p2 = await client.get("/api/v1/library/papers", params={"limit": 2, "offset": 2})
    assert p1.status_code == 200 and p2.status_code == 200
    assert p1.json()["total"] == 3
    assert len(p1.json()["papers"]) == 2
    assert len(p2.json()["papers"]) == 1


@pytest.mark.asyncio
async def test_patch_delete_and_workspace_membership_endpoints(client_and_db):
    client, factory = client_and_db

    ws1, ws2 = str(uuid.uuid4()), str(uuid.uuid4())
    async with factory() as session:
        session.add_all([WorkspaceModel(id=ws1, title="WS1"), WorkspaceModel(id=ws2, title="WS2")])
        await session.commit()

    await client.post(
        "/api/v1/library/papers",
        json={"id": "p-edit", "title": "Initial", "is_saved": False},
    )

    # PATCH save + metadata update
    patched = await client.patch(
        "/api/v1/library/papers/p-edit",
        json={"title": "Updated Title", "is_saved": True, "year": 2025},
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Updated Title"
    assert patched.json()["is_saved"] is True
    assert patched.json()["saved_at"] is not None
    assert patched.json()["year"] == 2025

    # PATCH unsave
    unsaved = await client.patch("/api/v1/library/papers/p-edit", json={"is_saved": False})
    assert unsaved.status_code == 200
    assert unsaved.json()["is_saved"] is False
    assert unsaved.json()["saved_at"] is None

    # PUT workspace membership (idempotent)
    link1 = await client.put(f"/api/v1/library/papers/p-edit/workspaces/{ws1}")
    link1_dup = await client.put(f"/api/v1/library/papers/p-edit/workspaces/{ws1}")
    link2 = await client.put(f"/api/v1/library/papers/p-edit/workspaces/{ws2}")
    assert link1.status_code == 200 and link1_dup.status_code == 200 and link2.status_code == 200

    listed = (await client.get("/api/v1/library/papers", params={"workspace_id": ws1})).json()
    assert len(listed["papers"]) == 1
    assert set(listed["papers"][0]["workspace_ids"]) == {ws1, ws2}

    # DELETE workspace membership keeps global paper
    unlinked = await client.delete(f"/api/v1/library/papers/p-edit/workspaces/{ws1}")
    assert unlinked.status_code == 200
    still_in_ws2 = (await client.get("/api/v1/library/papers", params={"workspace_id": ws2})).json()
    assert len(still_in_ws2["papers"]) == 1

    # Unlinking again -> 404
    assert (await client.delete(f"/api/v1/library/papers/p-edit/workspaces/{ws1}")).status_code == 404

    # DELETE global paper -> cascades workspace_papers
    deleted = await client.delete("/api/v1/library/papers/p-edit")
    assert deleted.status_code == 200
    assert (await client.delete("/api/v1/library/papers/p-edit")).status_code == 404

    async with factory() as session:
        links = (await session.execute(select(WorkspacePaperModel))).scalars().all()
        assert links == []


@pytest.mark.asyncio
async def test_library_api_validation_and_error_cases(client_and_db):
    client, _ = client_and_db

    # Invalid GET params -> 422
    assert (await client.get("/api/v1/library/papers", params={"origin": "bogus"})).status_code == 422
    assert (await client.get("/api/v1/library/papers", params={"limit": 0})).status_code == 422
    assert (await client.get("/api/v1/library/papers", params={"limit": 201})).status_code == 422
    assert (await client.get("/api/v1/library/papers", params={"offset": -1})).status_code == 422

    # Invalid POST -> 422 / 404
    assert (await client.post("/api/v1/library/papers", json={"title": "   "})).status_code == 422
    assert (await client.post("/api/v1/library/papers", json={"id": "no-title"})).status_code == 422
    assert (
        await client.post(
            "/api/v1/library/papers",
            json={"title": "Valid", "workspace_id": "missing-ws"},
        )
    ).status_code == 404

    # Missing paper / workspace -> 404
    assert (await client.patch("/api/v1/library/papers/missing", json={"title": "X"})).status_code == 404
    assert (await client.delete("/api/v1/library/papers/missing")).status_code == 404
    assert (await client.put("/api/v1/library/papers/missing/workspaces/ws-x")).status_code == 404
    assert (await client.delete("/api/v1/library/papers/missing/workspaces/ws-x")).status_code == 404
