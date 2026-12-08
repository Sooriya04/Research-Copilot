import os
import tempfile
import pytest
from unittest.mock import AsyncMock, MagicMock
from httpx import ASGITransport, AsyncClient

import pymupdf as fitz
from src.api.app import app
from src.core.database import AsyncSessionLocal
from src.engines.paper_drift_client import PaperDriftClient
from src.rag.embeddings import BaseEmbeddingProvider
from src.rag.ingestion import (
    CHUNK_STREAM_SIZE,
    LARGE_FILE_THRESHOLD_BYTES,
    MAX_IN_MEMORY_PDF_SIZE,
    DiskSpooledPDFBuffer,
    PaperIngestionService,
    stream_upload_to_spooled_buffer,
)


class MockEmbeddingProvider(BaseEmbeddingProvider):
    async def embed_text(self, text: str):
        return [0.05] * 768

    async def embed_batch(self, texts):
        return [[0.05] * 768 for _ in texts]


def _create_synthetic_pdf(page_count: int = 3) -> bytes:
    """Generate a real multi-page PDF in memory with distinct section headers."""
    doc = fitz.open()
    sections = [
        ("1. Introduction", "Recent advancements in transformer reasoning and chain-of-thought prompting."),
        ("3. Methodology", "We propose a bounded streaming memory parser for bulk PDF processing."),
        ("4. Experiments", "Evaluating memory footprint across 50MB+ synthetic document workloads."),
    ]
    for i in range(page_count):
        page = doc.new_page()
        sec_title, sec_body = sections[i % len(sections)]
        page.insert_text(
            (50, 72),
            f"Synthetic Paper on Streaming Memory\n\nAbstract: Exploring OOM mitigations in bulk RAG.\n\n{sec_title}\n{sec_body}",
        )
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_max_in_memory_pdf_size_constant():
    """Verify standard MAX_IN_MEMORY_PDF_SIZE is 50MB and backward compatible."""
    assert MAX_IN_MEMORY_PDF_SIZE == 50 * 1024 * 1024
    assert LARGE_FILE_THRESHOLD_BYTES == MAX_IN_MEMORY_PDF_SIZE
    assert CHUNK_STREAM_SIZE == 1024 * 1024


def test_disk_spooled_pdf_buffer_in_memory_and_rollover():
    """Verify DiskSpooledPDFBuffer stays in memory below threshold and rolls to disk above it."""
    # 1. Under threshold
    small_buf = DiskSpooledPDFBuffer(max_size=1024)
    small_buf.write(b"x" * 500)
    assert not small_buf.is_rolled_to_disk
    assert small_buf.file_path is None
    small_buf.close()

    # 2. Exceed threshold
    large_buf = DiskSpooledPDFBuffer(max_size=1024)
    large_buf.write(b"x" * 2048)
    assert large_buf.is_rolled_to_disk
    path = large_buf.file_path
    assert path is not None
    assert os.path.exists(path)
    assert os.path.getsize(path) == 2048

    # 3. Clean close deletes file
    large_buf.close()
    assert not os.path.exists(path)


def test_disk_spooled_pdf_buffer_50mb_threshold_rollover():
    """Verify that writing > 50MB triggers disk spooling and chunked cleanup cleanly."""
    threshold = MAX_IN_MEMORY_PDF_SIZE  # 50MB
    buf = DiskSpooledPDFBuffer(max_size=threshold)
    chunk = b"P" * (1024 * 1024)  # 1MB chunk

    # Write 49MB -> should remain unrolled in memory
    for _ in range(49):
        buf.write(chunk)
    assert buf.is_rolled_to_disk is False
    assert buf.file_path is None

    # Write 2 more MB (total 51MB > 50MB) -> triggers rollover to disk
    buf.write(chunk)
    buf.write(chunk)
    assert buf.is_rolled_to_disk is True
    disk_path = buf.file_path
    assert disk_path is not None
    assert os.path.exists(disk_path)
    assert os.path.getsize(disk_path) == 51 * 1024 * 1024

    buf.close()
    assert not os.path.exists(disk_path)


@pytest.mark.asyncio
async def test_stream_upload_to_spooled_buffer():
    """Verify stream_upload_to_spooled_buffer reads async chunks properly."""
    class AsyncDummyUpload:
        def __init__(self, data: bytes, chunk_size: int = 128):
            self.data = data
            self.chunk_size = chunk_size
            self.offset = 0

        async def read(self, size: int = -1):
            if self.offset >= len(self.data):
                return b""
            read_size = self.chunk_size if size < 0 else min(size, self.chunk_size)
            chunk = self.data[self.offset : self.offset + read_size]
            self.offset += len(chunk)
            return chunk

    data = b"Streamed payload chunk test " * 50
    mock_upload = AsyncDummyUpload(data, chunk_size=64)

    spooled = await stream_upload_to_spooled_buffer(mock_upload, threshold=512, chunk_size=64)
    try:
        content = spooled.read()
        assert content == data
        assert spooled.is_rolled_to_disk
    finally:
        spooled.close()


@pytest.mark.asyncio
async def test_ingest_pdf_bytes_over_threshold_streaming_page_by_page():
    """Verify files larger than threshold use disk-spooled/streaming paths and iterative page cleanup."""
    pdf_bytes = _create_synthetic_pdf(page_count=3)
    mock_drift = MagicMock(spec=PaperDriftClient)
    mock_drift.chunk_pdf = AsyncMock(return_value=[{"content": "drift chunk"}])

    # Enforce a small threshold (500 bytes) so our synthetic PDF (> 1000 bytes) triggers large-file mode
    service = PaperIngestionService(
        embedding_provider=MockEmbeddingProvider(),
        paper_drift_client=mock_drift,
        large_file_threshold=500,
    )

    async with AsyncSessionLocal() as db:
        doc = await service.ingest_pdf_bytes(
            paper_id="test-spooled-large-001",
            pdf_bytes=pdf_bytes,
            db=db,
            threshold=500,
        )

        assert doc.id == "test-spooled-large-001"
        assert doc.page_count == 3
        # Ensure paper-drift sidecar was bypassed for large/spooled file to prevent memory buffering
        mock_drift.chunk_pdf.assert_not_called()
        # Verify metadata indicates disk spooling and iterative page-by-page streaming
        assert doc.metadata_json.get("spooled_to_disk") is True
        assert doc.metadata_json.get("streaming_page_by_page") is True
        assert "Synthetic Paper" in doc.title


@pytest.mark.asyncio
async def test_ingest_pdf_from_file_path_without_memory_loading():
    """Verify PaperIngestionService supports direct file paths without reading entire file into memory."""
    pdf_bytes = _create_synthetic_pdf(page_count=2)

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(pdf_bytes)
        tf.flush()
        temp_path = tf.name

    try:
        service = PaperIngestionService(
            embedding_provider=MockEmbeddingProvider(),
            large_file_threshold=500,
        )

        async with AsyncSessionLocal() as db:
            doc = await service.ingest_pdf_stream(
                paper_id="test-filepath-ingest-002",
                pdf_source=temp_path,
                db=db,
                threshold=500,
            )

            assert doc.id == "test-filepath-ingest-002"
            assert doc.page_count == 2
            assert doc.metadata_json.get("streaming_page_by_page") is True
            # The caller's source file must still exist
            assert os.path.exists(temp_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


@pytest.mark.asyncio
async def test_api_multipart_pdf_upload_stream():
    """Verify POST /api/v1/papers/{paper_id}/ingest streams multipart files via SpooledTemporaryFile."""
    pdf_bytes = _create_synthetic_pdf(page_count=2)
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        paper_id = "test-api-multipart-stream-003"
        files = {
            "file": ("streamed_architecture.pdf", pdf_bytes, "application/pdf"),
        }
        data = {
            "title": "Streamed Multipart Architecture Paper",
        }

        resp = await client.post(
            f"/api/v1/papers/{paper_id}/ingest",
            files=files,
            data=data,
        )

        assert resp.status_code == 200
        res_data = resp.json()
        assert res_data["status"] == "success"
        assert res_data["paper_id"] == paper_id
        assert res_data["page_count"] == 2
        assert res_data["title"] == "Streamed Multipart Architecture Paper"


@pytest.mark.asyncio
async def test_api_multipart_empty_pdf_rejected():
    """Verify empty or corrupted uploads (< 100 bytes) are rejected with 400 Bad Request."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        paper_id = "test-api-corrupt-pdf-004"
        files = {
            "file": ("corrupt.pdf", b"too short", "application/pdf"),
        }

        resp = await client.post(
            f"/api/v1/papers/{paper_id}/ingest",
            files=files,
        )

        assert resp.status_code == 400
        assert "empty or corrupted" in resp.json()["detail"].lower()
