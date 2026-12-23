"""Background PDF ingestion package (Task I3)."""

from src.ingest.safe_fetch import IngestError, safe_fetch_pdf
from src.ingest.pdf_source import AcquiredPdf, acquire_pdf

__all__ = ["AcquiredPdf", "IngestError", "acquire_pdf", "safe_fetch_pdf"]
