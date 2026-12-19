import hashlib
from pathlib import Path
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.api.app import app
from src.core.config import settings
from src.core.database import get_db, set_sqlite_pragma
from src.core.models import Base, LibraryPaperModel


def _make_pdf_bytes(text: str) -> bytes:
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
async def client_and_uploads(tmp_path, monkeypatch):
    db_file = tmp_path / "upload_file_test.db"
    uploads_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "uploads_dir", uploads_dir)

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
            yield client, factory, uploads_dir
    finally:
        app.dependency_overrides.pop(get_db, None)
        await test_engine.dispose()


@pytest.mark.asyncio
async def test_upload_streams_sha256_deduplicates_and_serves_file(client_and_uploads):
    client, factory, uploads_dir = client_and_uploads
    pdf_bytes = _make_pdf_bytes("Connectome-Constrained Neural Network Upload Test")
    expected_hash = hashlib.sha256(pdf_bytes).hexdigest()

    # First upload
    r1 = await client.post(
        "/api/v1/paper/upload",
        files={"file": ("ccnn_paper.pdf", pdf_bytes, "application/pdf")},
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "success"
    lib_id = d1["library_paper_id"]
    assert lib_id == f"upload-{expected_hash}"
    assert d1["paper"]["id"].startswith("upload-ccnn-paper")
    assert d1["paper"]["pdf_url"] == f"/api/v1/library/papers/{lib_id}/file"
    assert "markdown" in d1["paper"]

    stored_file = uploads_dir / f"{expected_hash}.pdf"
    assert stored_file.is_file()
    assert stored_file.read_bytes() == pdf_bytes

    # Duplicate upload with different filename -> reuses same file and LibraryPaperModel row
    r2 = await client.post(
        "/api/v1/paper/upload",
        files={"file": ("ccnn_copy.pdf", pdf_bytes, "application/pdf")},
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["library_paper_id"] == lib_id

    pdf_files_on_disk = list(uploads_dir.glob("*.pdf"))
    assert len(pdf_files_on_disk) == 1

    async with factory() as session:
        rows = (await session.execute(select(LibraryPaperModel))).scalars().all()
        assert len(rows) == 1
        assert rows[0].id == lib_id
        assert rows[0].origin == "uploaded"
        assert rows[0].file_hash == expected_hash
        assert Path(rows[0].file_path).resolve() == stored_file.resolve()

    # Retrieve persisted file via GET /api/v1/library/papers/{id}/file
    file_resp = await client.get(f"/api/v1/library/papers/{lib_id}/file")
    assert file_resp.status_code == 200
    assert file_resp.headers["content-type"] == "application/pdf"
    assert file_resp.content == pdf_bytes


@pytest.mark.asyncio
async def test_library_file_missing_and_path_traversal_blocked(client_and_uploads, tmp_path):
    client, factory, _ = client_and_uploads

    # Missing paper -> 404
    assert (await client.get("/api/v1/library/papers/nonexistent/file")).status_code == 404

    # URL path traversal -> 404
    assert (await client.get("/api/v1/library/papers/../../etc/passwd/file")).status_code == 404

    # Create a secret file outside uploads_dir and point a DB row's file_path at it
    outside_secret = tmp_path / "secret.pdf"
    outside_secret.write_bytes(b"%PDF-1.4\nSECRET")

    async with factory() as session:
        session.add(
            LibraryPaperModel(
                id="traversal-test",
                title="Traversal Test",
                origin="uploaded",
                file_hash="../secret",
                file_path=str(outside_secret),
            )
        )
        session.add(
            LibraryPaperModel(
                id="missing-disk-file",
                title="Missing Disk File",
                origin="uploaded",
                file_hash="deadbeef" * 8,
                file_path=str(tmp_path / "uploads" / ("deadbeef" * 8 + ".pdf")),
            )
        )
        await session.commit()

    # Outside uploads_dir must be rejected with 404
    assert (await client.get("/api/v1/library/papers/traversal-test/file")).status_code == 404
    # Missing file on disk -> 404
    assert (await client.get("/api/v1/library/papers/missing-disk-file/file")).status_code == 404
