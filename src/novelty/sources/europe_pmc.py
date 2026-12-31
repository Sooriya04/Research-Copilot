"""
src/novelty/sources/europe_pmc.py
File use: Europe PMC / PubMed SearchSource adapter reusing MultiProviderSearchEngine.search_europepmc.
"""

from typing import Any, List, Optional

from src.engines.multi_provider_search import MultiProviderSearchEngine
from src.novelty.sources.base import SearchSource
from src.novelty.sources.schemas import SourceError, SourcePaper, normalize_doi


class EuropePmcSource(SearchSource):
    """Keyless SearchSource adapter for Europe PMC / PubMed."""

    name = "europe_pmc"

    def __init__(self, engine: Optional[MultiProviderSearchEngine] = None) -> None:
        self.configured = True
        self.enabled = True
        self.note = "keyless (Europe PMC / PubMed)"
        self._engine = engine or MultiProviderSearchEngine(timeout=15.0)

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        year_from: Optional[int] = None,
        from_date: Optional[str] = None,
    ) -> List[SourcePaper]:
        capped = max(1, min(int(limit), 25))
        eff_year = year_from
        if eff_year is None and from_date and len(from_date) >= 4:
            try:
                eff_year = int(from_date[:4])
            except ValueError:
                eff_year = None

        try:
            raw_papers = await self._engine.search_europepmc(query, limit=capped)
        except Exception as exc:
            raise SourceError(
                "europe_pmc_error",
                f"europe_pmc error ({type(exc).__name__})",
                retryable=True,
                status_kind="error",
            ) from exc

        results: List[SourcePaper] = []
        for rank, p in enumerate(raw_papers, start=1):
            if eff_year is not None and p.year is not None and p.year < eff_year:
                continue
            authors = [
                (getattr(a, "name", None) or str(a)).strip()
                for a in (p.authors or [])
                if (getattr(a, "name", None) or str(a)).strip()
            ][:10]
            pmcid = getattr(p, "pmcid", None)
            pdf_url = p.pdf_url
            if not pdf_url and pmcid:
                pdf_url = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf"
            results.append(
                SourcePaper(
                    source=self.name,
                    source_id=str(pmcid or getattr(p, "pmid", None) or p.id or p.title[:64]),
                    title=p.title,
                    abstract=(p.abstract or "").strip() or None,
                    year=p.year,
                    published_date=None,
                    authors=authors,
                    venue="Europe PMC / PubMed",
                    doi=normalize_doi(p.doi),
                    arxiv_id=None,
                    openalex_id=None,
                    url=p.url,
                    pdf_url=pdf_url,
                    citation_count=p.citation_count if isinstance(p.citation_count, int) else None,
                    kind="paper",
                    query=query,
                    rank=rank,
                    sources=[self.name],
                    abstract_is_snippet=False,
                )
            )
            if len(results) >= capped:
                break
        return results
