"""
src/novelty/sources/searqon.py
File use: Searqon wrapper implementing SearchSource. Reuses SearqonClient.search()
and marks abstracts as snippets; detects code (github.com) and paper (arxiv.org/abs) kinds.
"""

from typing import Any, List, Optional
from urllib.parse import urlparse

from src.core.config import settings
from src.novelty.sources.base import SearchSource
from src.novelty.sources.schemas import PaperKind, SourceError, SourcePaper, normalize_arxiv_id


class SearqonSource(SearchSource):
    """SearchSource adapter wrapping the existing SearqonClient."""

    name = "searqon"

    def __init__(self, client: Optional[Any] = None) -> None:
        base_url = (getattr(settings, "searqon_base_url", "") or "").strip()
        web_enabled = bool(getattr(settings, "web_search_enabled", True))
        self.configured = bool(base_url)
        self.enabled = web_enabled and self.configured
        self.note = None if self.enabled else "disabled or not configured"
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            from src.engines.searqon_client import SearqonClient
            self._client = SearqonClient(enabled=self.enabled)
        return self._client

    @staticmethod
    def _classify_url(url: str) -> tuple[PaperKind, Optional[str]]:
        if not url:
            return "web", None
        try:
            parsed = urlparse(url)
            host = parsed.netloc.lower().replace("www.", "")
            path = parsed.path or ""
        except Exception:
            return "web", None
        if host == "github.com":
            return "code", None
        if host == "arxiv.org" and path.startswith("/abs/"):
            return "paper", normalize_arxiv_id(url)
        return "web", None

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        year_from: Optional[int] = None,
        from_date: Optional[str] = None,
    ) -> List[SourcePaper]:
        if not self.enabled:
            raise SourceError("disabled", "Searqon is disabled or not configured", status_kind="disabled")
        capped = max(1, min(int(limit), 25))
        try:
            client = self._get_client()
            try:
                raw_items = await client.search(query=query, limit=capped, scrape=False, raise_on_error=True)
            except TypeError:
                raw_items = await client.search(query=query, limit=capped, scrape=False)
        except Exception as exc:
            raise SourceError(
                "searqon_error",
                f"searqon error ({type(exc).__name__})",
                retryable=True,
                status_kind="error",
            ) from exc

        results: List[SourcePaper] = []
        for rank, item in enumerate(raw_items[:capped], start=1):
            url = (getattr(item, "url", "") or "").strip()
            title = (getattr(item, "title", "") or "").strip()
            if not title:
                continue
            snippet = (getattr(item, "snippet", "") or "").strip() or None
            kind, arxiv_id = self._classify_url(url)
            pub_date = getattr(item, "published_at", None) or None
            year_val: Optional[int] = None
            if pub_date and len(pub_date) >= 4:
                try:
                    year_val = int(pub_date[:4])
                except ValueError:
                    year_val = None
            results.append(
                SourcePaper(
                    source=self.name,
                    source_id=str(arxiv_id or url or title[:64]),
                    title=title,
                    abstract=snippet,
                    year=year_val,
                    published_date=pub_date,
                    authors=[],
                    venue=(getattr(item, "domain", "") or None),
                    doi=None,
                    arxiv_id=arxiv_id,
                    openalex_id=None,
                    url=url or None,
                    pdf_url=None,
                    citation_count=None,
                    kind=kind,
                    query=query,
                    rank=rank,
                    sources=[self.name],
                    abstract_is_snippet=True,
                )
            )
        return results
