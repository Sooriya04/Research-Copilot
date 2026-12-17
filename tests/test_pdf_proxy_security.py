import httpx
import pytest
from fastapi import HTTPException

from src.api import routes_search


class _MockStreamResp:
    def __init__(self, status_code: int, headers=None, chunks=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_bytes(self):
        for c in self._chunks:
            yield c


class _MockClient:
    def __init__(self, handler):
        self._handler = handler

    def stream(self, method: str, url: str):
        return self._handler(url)


@pytest.mark.asyncio
async def test_pdf_proxy_blocks_ssrf_redirect():
    def handler(url: str):
        return _MockStreamResp(302, headers={"location": "http://127.0.0.1:8080/secret.pdf"})

    with pytest.raises(HTTPException) as exc_info:
        await routes_search._fetch_validated_pdf(_MockClient(handler), "https://example.com/paper.pdf")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_pdf_proxy_rejects_oversized_stream(monkeypatch):
    monkeypatch.setattr(routes_search, "MAX_PROXY_PDF_BYTES", 100)

    def handler(url: str):
        return _MockStreamResp(
            200,
            headers={"content-type": "application/pdf"},
            chunks=[b"%PDF-1.4\n" + b"A" * 60, b"B" * 60],
        )

    with pytest.raises(HTTPException) as exc_info:
        await routes_search._fetch_validated_pdf(_MockClient(handler), "https://example.com/huge.pdf")
    assert exc_info.value.status_code == 413


@pytest.mark.asyncio
async def test_pdf_proxy_allows_valid_redirect_and_pdf(monkeypatch):
    monkeypatch.setattr(routes_search, "validate_pdf_proxy_url", lambda u: None)

    def handler(url: str):
        if url == "https://example.com/start":
            return _MockStreamResp(302, headers={"location": "https://cdn.example.com/final.pdf"})
        return _MockStreamResp(
            200,
            headers={"content-type": "application/pdf"},
            chunks=[b"%PDF-1.4\nhello"],
        )

    status_code, ct, body = await routes_search._fetch_validated_pdf(_MockClient(handler), "https://example.com/start")
    assert status_code == 200
    assert ct == "application/pdf"
    assert body.startswith(b"%PDF-1.4")
