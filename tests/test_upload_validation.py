import io
import pytest
from fastapi import HTTPException, UploadFile
from httpx import ASGITransport, AsyncClient

from src.api import routes_paper_intelligence
from src.api.app import app


@pytest.mark.asyncio
async def test_upload_rejects_none_filename():
    upload = UploadFile(file=io.BytesIO(b"%PDF-1.4\n" + b"0" * 120), filename=None)
    with pytest.raises(HTTPException) as exc_info:
        await routes_paper_intelligence.upload_pdf_endpoint(file=upload, topic=None)
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_upload_rejects_non_pdf_extension():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/paper/upload",
            files={"file": ("notes.txt", b"hello world" * 20, "text/plain")},
        )
        assert resp.status_code == 400


@pytest.mark.asyncio
async def test_upload_rejects_oversized_pdf(monkeypatch):
    monkeypatch.setattr(routes_paper_intelligence, "MAX_UPLOAD_PDF_BYTES", 256)
    monkeypatch.setattr(routes_paper_intelligence, "UPLOAD_READ_CHUNK_BYTES", 64)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/paper/upload",
            files={"file": ("big.pdf", b"%PDF-1.4\n" + b"A" * 512, "application/pdf")},
        )
        assert resp.status_code == 413


@pytest.mark.asyncio
async def test_upload_accepts_valid_pdf():
    import pymupdf as fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Research Copilot Upload Validation Test")
    pdf_bytes = doc.tobytes()
    doc.close()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/paper/upload",
            files={"file": ("valid_paper.pdf", pdf_bytes, "application/pdf")},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert data["paper"]["id"].startswith("upload-valid-paper")
