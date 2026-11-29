"""
Module: src/intelligence/citations.py

What this file does:
Provides domain services for citation graph analysis, provenance tracking, identifier
sanitization, and primary academic source verification.

Classes:
- CitationProvenanceService: Handles identifier normalization, scientific provenance
  determination, citation graph extraction, and reference verification.
"""
import re
from typing import Any, Dict, List, Optional, Tuple


class CitationProvenanceService:
    """Service handling paper citation graphs, provenance tracking, and reference verification."""

    @staticmethod
    def clean_identifier(identifier: str) -> Tuple[str, Optional[str]]:
        """
        Cleans and sanitizes paper identifiers, stripping redundant prefixes
        and extracting normalized arXiv IDs when applicable.

        Returns:
            Tuple[str, Optional[str]]: (sanitized_raw_id, clean_arxiv_id)
        """
        raw_id = (identifier or "").strip()
        # Clean double prefixes like arxiv:s2: or arxiv:doi:
        if raw_id.lower().startswith("arxiv:s2:") or raw_id.lower().startswith("arxiv:doi:"):
            raw_id = raw_id[6:]

        clean_arxiv = None
        if (
            raw_id.lower().startswith("arxiv:")
            or re.match(r"^\d{4}\.\d{4,5}", raw_id)
            or re.match(r"^[a-z\-]+/\d{7}", raw_id)
        ):
            clean_arxiv = re.sub(r"^arxiv:\s*", "", raw_id, flags=re.IGNORECASE).strip()

        return raw_id, clean_arxiv

    @staticmethod
    def resolve_primary_source(
        canon: Optional[Any],
        raw_id: str,
        gn_data: Optional[Dict[str, Any]] = None,
    ) -> str:
        """
        Determines the primary scientific source provenance (e.g., Semantic Scholar,
        arXiv, Open Access, CrossRef) for a paper record.
        """
        if canon and getattr(canon, "sources", None):
            return canon.sources[0].source_name.upper()
        if "s2:" in raw_id.lower():
            return "Semantic Scholar"
        if gn_data and gn_data.get("primary_source"):
            return gn_data["primary_source"]
        if raw_id.lower().startswith("arxiv:") or (re.match(r"^\d{4}\.\d{4,5}", raw_id)):
            return "arXiv"
        return "Open Access"

    @staticmethod
    def build_fallback_title(raw_id: str, clean_arxiv: Optional[str]) -> str:
        """Constructs a deterministic scientific title fallback when metadata is missing."""
        if clean_arxiv and (
            re.match(r"^\d{4}\.\d{4,5}", clean_arxiv) or re.match(r"^[a-z\-]+/\d{7}", clean_arxiv)
        ):
            return f"arXiv:{clean_arxiv}"
        return raw_id or "Untitled Research Document"

    @staticmethod
    def extract_authors(
        canon: Optional[Any],
        paper_entity: Optional[Any],
        gn_data: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Extracts a normalized list of author names across multiple data models."""
        authors: List[str] = []
        if canon and getattr(canon, "authors", None):
            authors = [a.name if hasattr(a, "name") else str(a) for a in canon.authors]
        elif gn_data and gn_data.get("authors"):
            for a in gn_data["authors"]:
                if isinstance(a, dict) and "name" in a:
                    authors.append(a["name"])
                elif isinstance(a, str):
                    authors.append(a)
        elif paper_entity and getattr(paper_entity, "authors", None):
            for a in paper_entity.authors:
                authors.append(a.name if hasattr(a, "name") else str(a))
        return authors
