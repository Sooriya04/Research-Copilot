import asyncio
from datetime import datetime, timezone
import os
import tempfile
import time
from typing import Any, BinaryIO, Dict, List, Optional, Tuple, Union
import pymupdf as fitz
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from src.core.logger import logger
from src.core.models import PaperChunkModel, PaperDocumentModel, PaperCacheModel
from src.engines.paper_drift_client import PaperDriftClient
from src.rag.chunker import DocumentChunk, PaperChunker
from src.rag.embeddings import BaseEmbeddingProvider, EmbeddingUnavailable, get_embedding_provider

MAX_IN_MEMORY_PDF_SIZE: int = 50 * 1024 * 1024  # 50MB
LARGE_FILE_THRESHOLD_BYTES: int = MAX_IN_MEMORY_PDF_SIZE  # Backward-compatible alias
CHUNK_STREAM_SIZE: int = 1024 * 1024  # 1MB


class DiskSpooledPDFBuffer(tempfile.SpooledTemporaryFile):
    """Memory-conscious PDF buffer that holds files <= max_size (default 50MB) in memory,
    and automatically rolls over to a NamedTemporaryFile on disk when exceeding max_size.
    
    Provides .file_path property when rolled over so external C-libraries like PyMuPDF
    can open the file directly via disk path without memory duplication.
    """

    def __init__(
        self,
        max_size: int = MAX_IN_MEMORY_PDF_SIZE,
        mode: str = "w+b",
        dir: Optional[str] = None,
        prefix: str = "research_copilot_pdf_",
    ):
        super().__init__(max_size=max_size, mode=mode, dir=dir, prefix=prefix)
        self._disk_path: Optional[str] = None
        self._owns_disk_file: bool = True
        self._target_mode: str = mode
        self._target_dir: Optional[str] = dir
        self._target_prefix: str = prefix

    def rollover(self) -> None:
        if self._rolled:
            return
        file = self._file
        newfile = self._file = tempfile.NamedTemporaryFile(
            mode=self._target_mode,
            suffix=".pdf",
            prefix=self._target_prefix,
            dir=self._target_dir,
            delete=False,
        )
        self._disk_path = newfile.name
        self._owns_disk_file = True
        pos = file.tell()
        newfile.write(file.getvalue())
        newfile.seek(pos, 0)
        self._rolled = True

    @property
    def file_path(self) -> Optional[str]:
        """Return the on-disk file path if rolled over to disk, otherwise None."""
        if self._rolled and self._disk_path:
            return self._disk_path
        return None

    @property
    def is_rolled_to_disk(self) -> bool:
        """Return whether buffer has rolled over to disk."""
        return bool(self._rolled)

    def close(self) -> None:
        """Close the buffer and cleanly delete the temporary file on disk if created."""
        disk_path = self._disk_path
        owns_disk_file = getattr(self, "_owns_disk_file", True)
        try:
            super().close()
        finally:
            if owns_disk_file and disk_path and os.path.exists(disk_path):
                try:
                    os.remove(disk_path)
                except OSError:
                    pass
                self._disk_path = None

    def __exit__(self, exc: Any, value: Any, tb: Any) -> None:
        self.close()


async def stream_upload_to_spooled_buffer(
    file: Any,
    threshold: int = MAX_IN_MEMORY_PDF_SIZE,
    chunk_size: int = CHUNK_STREAM_SIZE,
) -> DiskSpooledPDFBuffer:
    """Stream an uploaded file chunk-by-chunk into a disk-spooled buffer,
    avoiding loading files > threshold (50MB) entirely into memory.
    """
    spooled = DiskSpooledPDFBuffer(max_size=threshold)
    try:
        while True:
            if hasattr(file, "read"):
                res = file.read(chunk_size)
                if asyncio.iscoroutine(res):
                    chunk = await res
                else:
                    chunk = res
            else:
                break
            if not chunk:
                break
            spooled.write(chunk)
        spooled.seek(0)
        return spooled
    except Exception:
        spooled.close()
        raise


class PaperIngestionService:
    """End-to-end ingestion service: PDF parsing -> chunking -> embeddings -> SQLite persistence.
    
    Supports AST-aware semantic chunking via paper-drift sidecar (:7490) with transparent,
    graceful fallback to PyMuPDF. Enforces chunked streaming and disk-spooled buffers for PDFs > 50MB.
    """

    def __init__(
        self,
        chunker: Optional[PaperChunker] = None,
        embedding_provider: Optional[BaseEmbeddingProvider] = None,
        paper_drift_client: Optional[PaperDriftClient] = None,
        large_file_threshold: int = LARGE_FILE_THRESHOLD_BYTES,
        chunk_stream_size: int = CHUNK_STREAM_SIZE,
    ):
        self.chunker = chunker or PaperChunker()
        self.embedding_provider = embedding_provider or get_embedding_provider()
        self.paper_drift = paper_drift_client or PaperDriftClient()
        self.large_file_threshold = large_file_threshold
        self.chunk_stream_size = chunk_stream_size

    def _spool_pdf_input(
        self,
        pdf_input: Union[bytes, BinaryIO, tempfile.SpooledTemporaryFile, Any],
        threshold: Optional[int] = None,
    ) -> Tuple[DiskSpooledPDFBuffer, int, bool, bool]:
        """Normalize any PDF input (bytes, stream, or SpooledTemporaryFile) into a DiskSpooledPDFBuffer.
        
        Returns:
            Tuple of (spooled_buffer, total_bytes, was_spooled_to_disk, created_locally)
        """
        eff_threshold = threshold if threshold is not None else self.large_file_threshold
        chunk_size = self.chunk_stream_size

        if isinstance(pdf_input, (str, os.PathLike)):
            file_path = str(pdf_input)
            if not os.path.exists(file_path):
                raise FileNotFoundError(f"PDF file not found at: {file_path}")
            total_bytes = os.path.getsize(file_path)
            spooled = DiskSpooledPDFBuffer(max_size=eff_threshold)
            spooled._rolled = True
            spooled._disk_path = file_path
            spooled._owns_disk_file = False
            return spooled, total_bytes, True, True

        if isinstance(pdf_input, DiskSpooledPDFBuffer):
            pdf_input.seek(0, os.SEEK_END)
            total_bytes = pdf_input.tell()
            pdf_input.seek(0)
            return pdf_input, total_bytes, pdf_input.is_rolled_to_disk, False

        spooled = DiskSpooledPDFBuffer(max_size=eff_threshold)
        total_bytes = 0

        if isinstance(pdf_input, (bytes, bytearray, memoryview)):
            total_bytes = len(pdf_input)
            if total_bytes > eff_threshold:
                for offset in range(0, total_bytes, chunk_size):
                    spooled.write(pdf_input[offset : offset + chunk_size])
            else:
                spooled.write(pdf_input)
        elif hasattr(pdf_input, "read"):
            if hasattr(pdf_input, "seek"):
                try:
                    pdf_input.seek(0)
                except Exception:
                    pass
            while True:
                chunk = pdf_input.read(chunk_size)
                if not chunk:
                    break
                spooled.write(chunk)
                total_bytes += len(chunk)
        else:
            raise TypeError(f"Unsupported pdf_input type: {type(pdf_input)}")

        spooled.seek(0)
        return spooled, total_bytes, spooled.is_rolled_to_disk, True

    async def ingest_pdf_bytes(
        self,
        paper_id: str,
        pdf_bytes: Union[bytes, BinaryIO, tempfile.SpooledTemporaryFile, Any],
        title: Optional[str] = None,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        db: Optional[AsyncSession] = None,
        threshold: Optional[int] = None,
        authors: Optional[List[str]] = None,
        extract_graph: bool = True,
    ) -> PaperDocumentModel:
        """Parse raw PDF bytes or stream into chunks, embed them, and persist to SQLite.
        
        Attempts AST-aware semantic chunking via paper-drift (:7490) first for normal PDFs;
        for bulk PDFs > 50MB or on daemon failure, spools to disk and parses via PyMuPDF with
        memory-conscious iterative page release.
        """
        start_time = time.perf_counter()
        spooled, total_bytes, was_spooled_to_disk, created_locally = self._spool_pdf_input(
            pdf_bytes, threshold=threshold
        )

        try:
            if total_bytes < 100:
                raise ValueError(f"Invalid or empty PDF bytes provided for paper '{paper_id}'.")

            # 1. High-fidelity semantic chunking via paper-drift sidecar (:7490)
            # Only run paper-drift for non-huge files (<= threshold) because daemon HTTP payload buffers entire body
            drift_chunks = None
            eff_threshold = threshold if threshold is not None else self.large_file_threshold
            if self.paper_drift and not was_spooled_to_disk and total_bytes <= eff_threshold:
                try:
                    spooled.seek(0)
                    drift_bytes = spooled.read()
                    spooled.seek(0)
                    drift_chunks = await self.paper_drift.chunk_pdf(drift_bytes)
                except Exception as ex:
                    logger.debug("[PaperIngestion] paper-drift attempt note: %s", ex)

            if drift_chunks:
                try:
                    doc_chunks = [
                        DocumentChunk(
                            chunk_id=f"{paper_id}_c{idx}",
                            paper_id=paper_id,
                            chunk_index=idx,
                            content=c["content"],
                            page_number=int(c.get("page") or 1),
                            section=c.get("section") or "General",
                            token_count=len(c["content"].split()),
                            metadata={
                                "has_math": bool(c.get("has_math", False)),
                                "has_table": bool(c.get("has_table", False)),
                                "engine": "paper-drift",
                            },
                        )
                        for idx, c in enumerate(drift_chunks)
                        if c.get("content", "").strip()
                    ]

                    if doc_chunks:
                        detected_title = title or ""
                        detected_abstract = ""
                        max_page = 1
                        for c in drift_chunks:
                            p_num = int(c.get("page") or 1)
                            if p_num > max_page:
                                max_page = p_num
                            c_text = c.get("content", "")
                            c_sec = (c.get("section") or "").lower()
                            if not detected_title and p_num == 1:
                                first_line = c_text.split("\n")[0].strip()
                                if len(first_line) > 5:
                                    detected_title = first_line[:150]
                            if not detected_abstract and ("abstract" in c_sec or "abstract" in c_text.lower()[:200]):
                                detected_abstract = c_text.strip()[:1500]

                        if not detected_title:
                            detected_title = f"Research Paper {paper_id}"

                        doc_record = await self.ingest_chunks(
                            paper_id=paper_id,
                            title=detected_title,
                            chunks=doc_chunks,
                            page_count=max_page,
                            abstract=detected_abstract,
                            doi=doi,
                            arxiv_id=arxiv_id,
                            authors=authors,
                            metadata={"engine": "paper-drift", "total_chunks": len(doc_chunks)},
                            db=db,
                            extract_graph=extract_graph,
                        )
                        latency = round((time.perf_counter() - start_time) * 1000, 2)
                        logger.info(
                            "[PaperIngestion] Ingested paper '%s' via paper-drift (%d chunks) in %sms",
                            paper_id,
                            len(doc_chunks),
                            latency,
                        )
                        return doc_record
                except Exception as e:
                    logger.warning(
                        "[PaperIngestion] paper-drift chunk ingestion failed for '%s' (%s). Falling back to pymupdf.",
                        paper_id,
                        e,
                    )

            # 2. Resilient local fallback via PyMuPDF (fitz) with memory-conscious iterative page release
            doc = None
            try:
                if was_spooled_to_disk and spooled.file_path:
                    logger.info(
                        "[PaperIngestion] Large PDF '%s' (%d bytes > %dMB threshold) opened from disk spool '%s'.",
                        paper_id,
                        total_bytes,
                        eff_threshold // (1024 * 1024),
                        spooled.file_path,
                    )
                    doc = fitz.open(spooled.file_path)
                else:
                    spooled.seek(0)
                    doc = fitz.open(stream=spooled.read(), filetype="pdf")

                total_pages = len(doc)
                is_large = bool(was_spooled_to_disk or total_bytes > eff_threshold)

                if is_large:
                    # Memory-conscious page-by-page iterative extraction with explicit page cleanup (del page)
                    # to strictly avoid buffering large intermediate page structures in memory.
                    chunks: List[DocumentChunk] = []
                    chunk_counter = 0
                    current_section = "General"
                    detected_title = title or ""
                    detected_abstract = ""

                    for i in range(total_pages):
                        page = doc.load_page(i)
                        page_text = page.get_text("text") or ""

                        # Detect title and abstract from first page if needed
                        if i == 0:
                            if not detected_title and page_text:
                                first_lines = [l.strip() for l in page_text.split("\n") if len(l.strip()) > 3]
                                if first_lines:
                                    detected_title = first_lines[0][:150]
                            if not detected_abstract and page_text and "abstract" in page_text.lower():
                                parts = page_text.lower().split("abstract", 1)
                                if len(parts) > 1:
                                    detected_abstract = parts[1][:1200].strip()

                        # Incrementally chunk page content
                        if page_text.strip():
                            p_chunks = self.chunker.chunk_pages(
                                paper_id=paper_id,
                                pages=[{"page_number": i + 1, "text": page_text}],
                                fallback_section=current_section,
                            )
                            for pc in p_chunks:
                                pc.chunk_id = f"{paper_id}_c{chunk_counter}"
                                pc.chunk_index = chunk_counter
                                current_section = pc.section
                                chunks.append(pc)
                                chunk_counter += 1

                        # Explicit PyMuPDF page cleanup
                        if hasattr(doc, "_forget_page"):
                            doc._forget_page(page)
                        del page

                    if not detected_title:
                        detected_title = f"Research Paper {paper_id}"

                    doc_record = await self.ingest_chunks(
                        paper_id=paper_id,
                        title=detected_title,
                        chunks=chunks,
                        page_count=total_pages,
                        abstract=detected_abstract,
                        doi=doi,
                        arxiv_id=arxiv_id,
                        metadata={
                            "engine": "pymupdf",
                            "spooled_to_disk": was_spooled_to_disk,
                            "streaming_page_by_page": True,
                        },
                        db=db,
                    )
                else:
                    pages: List[Dict[str, Any]] = []

                    for i in range(total_pages):
                        page = doc.load_page(i)
                        page_text = page.get_text("text") or ""
                        pages.append({"page_number": i + 1, "text": page_text})
                        if hasattr(doc, "_forget_page"):
                            doc._forget_page(page)
                        del page

                    # Detect title if not supplied
                    detected_title = title or ""
                    if not detected_title and pages and pages[0]["text"]:
                        first_lines = [l.strip() for l in pages[0]["text"].split("\n") if len(l.strip()) > 3]
                        if first_lines:
                            detected_title = first_lines[0][:150]
                    if not detected_title:
                        detected_title = f"Research Paper {paper_id}"

                    # Detect abstract from page 1
                    abstract = ""
                    if pages and pages[0]["text"]:
                        p1 = pages[0]["text"]
                        if "abstract" in p1.lower():
                            parts = p1.lower().split("abstract", 1)
                            if len(parts) > 1:
                                abstract = parts[1][:1200].strip()

                    doc_record = await self.ingest_document(
                        paper_id=paper_id,
                        title=detected_title,
                        pages=pages,
                        abstract=abstract,
                        doi=doi,
                        arxiv_id=arxiv_id,
                        authors=authors,
                        metadata={"engine": "pymupdf", "spooled_to_disk": was_spooled_to_disk},
                        db=db,
                        extract_graph=extract_graph,
                    )

                latency = round((time.perf_counter() - start_time) * 1000, 2)
                logger.info(
                    "[PaperIngestion] Ingested paper '%s' via pymupdf (%d pages, spooled_disk=%s) in %sms",
                    paper_id,
                    total_pages,
                    was_spooled_to_disk,
                    latency,
                )
                return doc_record
            except Exception as e:
                logger.error("[PaperIngestion] PDF ingestion failed for '%s': %s", paper_id, e)
                raise
            finally:
                if doc is not None:
                    try:
                        doc.close()
                    except Exception:
                        pass
                try:
                    fitz.TOOLS.store_shrink(100)
                except Exception:
                    pass
        finally:
            if created_locally:
                spooled.close()

    async def ingest_pdf_stream(
        self,
        paper_id: str,
        pdf_source: Union[bytes, BinaryIO, tempfile.SpooledTemporaryFile, str, Any],
        title: Optional[str] = None,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        db: Optional[AsyncSession] = None,
        threshold: Optional[int] = None,
        authors: Optional[List[str]] = None,
        extract_graph: bool = True,
    ) -> PaperDocumentModel:
        """Parse PDF from a streaming buffer, file path, or bytes. Direct streaming entrypoint."""
        return await self.ingest_pdf_bytes(
            paper_id=paper_id,
            pdf_bytes=pdf_source,
            title=title,
            doi=doi,
            arxiv_id=arxiv_id,
            db=db,
            threshold=threshold,
        )

    async def ingest_document(
        self,
        paper_id: str,
        title: str,
        pages: List[Dict[str, Any]],
        abstract: str = "",
        authors: Optional[List[str]] = None,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        db: Optional[AsyncSession] = None,
        extract_graph: bool = True,
    ) -> PaperDocumentModel:
        """Core document ingestion: chunk pages, embed, and store in SQLite."""
        chunks: List[DocumentChunk] = self.chunker.chunk_pages(paper_id=paper_id, pages=pages)
        return await self.ingest_chunks(
            paper_id=paper_id,
            title=title,
            chunks=chunks,
            page_count=len(pages),
            abstract=abstract,
            authors=authors,
            doi=doi,
            arxiv_id=arxiv_id,
            metadata=metadata,
            db=db,
            extract_graph=extract_graph,
        )

    async def ingest_chunks(
        self,
        paper_id: str,
        title: str,
        chunks: List[DocumentChunk],
        page_count: int = 1,
        abstract: str = "",
        authors: Optional[List[str]] = None,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        db: Optional[AsyncSession] = None,
        extract_graph: bool = True,
    ) -> PaperDocumentModel:
        """Persist structured chunks, generate embeddings, and build graph."""
        if not db:
            raise ValueError("AsyncSession must be provided to persist paper document.")

        t0 = time.perf_counter()

        if not chunks:
            chunks = [
                DocumentChunk(
                    chunk_id=f"{paper_id}_c0",
                    paper_id=paper_id,
                    chunk_index=0,
                    content=title,
                    page_number=1,
                    section="Title",
                    token_count=len(title.split()),
                )
            ]

        # 1. Generate embeddings (all-or-nothing; degrade honestly to lexical_only if unavailable)
        chunk_texts = [c.content for c in chunks]
        emb_model: Optional[str] = None
        embeddings: List[Optional[List[float]]] = []
        embedding_state = "lexical_only"
        embedding_updated_at: Optional[datetime] = None

        try:
            real_embeddings = await self.embedding_provider.embed_batch(chunk_texts)
            emb_model = (
                getattr(self.embedding_provider, "model", None)
                or getattr(self.embedding_provider, "model_name", None)
            )
            embeddings = list(real_embeddings)
            non_empty = sum(1 for e in embeddings if isinstance(e, list) and len(e) > 0)
            if non_empty == len(chunks):
                embedding_state = "full"
                embedding_updated_at = datetime.now(timezone.utc)
            elif non_empty > 0:
                embedding_state = "partial"
                embedding_updated_at = datetime.now(timezone.utc)
            else:
                embedding_state = "lexical_only"
                emb_model = None
        except EmbeddingUnavailable as exc:
            logger.warning(
                "[PaperIngestion] Embeddings unavailable (%s) for '%s'; storing %d chunks as lexical_only: %s",
                exc.reason,
                paper_id,
                len(chunks),
                exc.message,
            )
            embeddings = [None] * len(chunks)
            emb_model = None
            embedding_state = "lexical_only"
            embedding_updated_at = None

        # 2. Upsert PaperDocumentModel in SQLite
        doc_stmt = select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id)
        res = await db.execute(doc_stmt)
        existing_doc = res.scalar_one_or_none()

        if existing_doc:
            existing_doc.title = title
            existing_doc.abstract = abstract or existing_doc.abstract
            existing_doc.doi = doi or existing_doc.doi
            existing_doc.arxiv_id = arxiv_id or existing_doc.arxiv_id
            existing_doc.authors_json = authors or existing_doc.authors_json
            existing_doc.page_count = max(page_count, existing_doc.page_count or 1)
            existing_doc.metadata_json = metadata or existing_doc.metadata_json
            existing_doc.embedding_state = embedding_state
            existing_doc.embedding_model = emb_model
            existing_doc.embedding_updated_at = embedding_updated_at
            paper_doc = existing_doc
        else:
            paper_doc = PaperDocumentModel(
                id=paper_id,
                title=title,
                abstract=abstract,
                authors_json=authors or [],
                doi=doi,
                arxiv_id=arxiv_id,
                page_count=page_count,
                metadata_json=metadata or {},
                embedding_state=embedding_state,
                embedding_model=emb_model,
                embedding_updated_at=embedding_updated_at,
            )
            db.add(paper_doc)

        # 3. Remove previous chunks for this paper
        await db.execute(delete(PaperChunkModel).where(PaperChunkModel.paper_id == paper_id))

        # 4. Insert new chunk records with tagged embeddings (dual-write blob + optional JSON)
        from src.core.config import settings as _cfg
        from src.rag.vecstore import vec_to_blob
        store_json = bool(getattr(_cfg, "embedding_store_json", True))

        stored_emb_count = 0
        for i, c in enumerate(chunks):
            emb = embeddings[i] if i < len(embeddings) else None
            has_vec = isinstance(emb, list) and len(emb) > 0
            if has_vec:
                stored_emb_count += 1
            chunk_rec = PaperChunkModel(
                id=c.chunk_id,
                paper_id=paper_id,
                chunk_index=c.chunk_index,
                content=c.content,
                page_number=c.page_number,
                section=c.section,
                token_count=c.token_count,
                embedding_json=(emb if (has_vec and store_json) else None),
                embedding_blob=(vec_to_blob(emb) if has_vec else None),
                embedding_model=emb_model if has_vec else None,
                embedding_dim=len(emb) if has_vec else None,
                metadata_json=c.metadata,
            )
            db.add(chunk_rec)

        await db.commit()
        await db.refresh(paper_doc)

        # 5. Extract and persist paper knowledge graph (entities & relationships)
        if extract_graph:
            try:
                from src.rag.graph_extractor import PaperGraphExtractor
                from src.rag.graph_store import PaperGraphStore
                extractor = PaperGraphExtractor()
                store = PaperGraphStore()
                raw_chunks_dict = [
                    {
                        "chunk_id": c.chunk_id,
                        "content": c.content,
                        "page_number": c.page_number,
                        "section": c.section,
                    }
                    for c in chunks
                ]
                entities, relationships = extractor.extract_graph(
                    paper_id=paper_id,
                    paper_title=title,
                    chunks=raw_chunks_dict,
                    authors=authors,
                )
                await store.save_graph(paper_id=paper_id, entities=entities, relationships=relationships, db=db)
            except Exception as e:
                logger.warning("[PaperIngestion] Graph extraction note: %s", e)

        # 6. Invalidate active Redis cache to prevent stale context
        try:
            from src.rag.active_cache import get_active_paper_cache
            cache = get_active_paper_cache()
            await cache.invalidate_paper(paper_id)
        except Exception as e:
            logger.warning("[PaperIngestion] Cache invalidation note: %s", e)

        elapsed = round((time.perf_counter() - t0) * 1000, 2)
        logger.info(
            "[PaperIngestion] Ingested paper '%s': %d chunks, %d embeddings (state=%s) in %sms",
            paper_id,
            len(chunks),
            stored_emb_count,
            embedding_state,
            elapsed,
        )
        return paper_doc

    async def ensure_paper_indexed(self, paper_id: str, db: AsyncSession) -> bool:
        """Check if paper is already indexed with chunks; if not, attempt recovery from paper_cache."""
        stmt = select(PaperChunkModel.id).where(PaperChunkModel.paper_id == paper_id).limit(1)
        res = await db.execute(stmt)
        if res.scalar_one_or_none() is not None:
            return True

        # Check paper_cache
        cache_stmt = select(PaperCacheModel).where(PaperCacheModel.id == paper_id)
        cache_res = await db.execute(cache_stmt)
        cached = cache_res.scalar_one_or_none()
        if cached:
            # Construct synthetic pages from cached text/sections
            pages = []
            if cached.sections_json and isinstance(cached.sections_json, list):
                for idx, sec in enumerate(cached.sections_json):
                    sec_name = sec.get("title", f"Section {idx + 1}")
                    sec_text = sec.get("content", "")
                    pages.append({"page_number": idx + 1, "text": f"{sec_name}\n\n{sec_text}"})
            elif cached.full_text:
                # Segment full text across artificial pages
                full_len = len(cached.full_text)
                stride = 3000
                p_idx = 1
                for s in range(0, full_len, stride):
                    pages.append({"page_number": p_idx, "text": cached.full_text[s : s + stride]})
                    p_idx += 1
            else:
                pages.append({"page_number": 1, "text": f"{cached.title}\n\n{cached.abstract}"})

            await self.ingest_document(
                paper_id=paper_id,
                title=cached.title,
                pages=pages,
                abstract=cached.abstract,
                authors=cached.authors_json,
                doi=cached.doi,
                arxiv_id=cached.arxiv_id,
                db=db,
            )
            return True

        return False
