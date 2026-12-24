import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Integer, SmallInteger, Float, Text, Boolean, DateTime, ForeignKey, JSON, Index, LargeBinary
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()

def utcnow():
    return datetime.now(timezone.utc)

class ProjectModel(Base):
    """Workbench research projects."""
    __tablename__ = "projects"
    
    id = Column(String, primary_key=True, index=True)
    title = Column(String, nullable=False)
    description = Column(Text, default="")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    metadata_json = Column(JSON, default=dict)
    
    sessions = relationship("SessionModel", back_populates="project", cascade="all, delete-orphan")

class WorkspaceModel(Base):
    """User research workspace."""
    __tablename__ = "workspaces"
    
    id = Column(String, primary_key=True, index=True)
    title = Column(String, nullable=False)
    description = Column(Text, default="")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)
    state_json = Column(JSON, default=dict)

    memories = relationship(
        "WorkspaceMemoryModel",
        back_populates="workspace",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    chat_threads = relationship(
        "ChatThreadModel",
        back_populates="workspace",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    workspace_papers = relationship(
        "WorkspacePaperModel",
        back_populates="workspace",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

class SessionModel(Base):
    """Research sessions and query states."""
    __tablename__ = "sessions"
    
    id = Column(String, primary_key=True, index=True)
    project_id = Column(String, ForeignKey("projects.id"), nullable=True)
    query = Column(Text, nullable=False)
    status = Column(String, default="active")  # active, completed, failed
    created_at = Column(DateTime, default=utcnow)
    state_json = Column(JSON, default=dict)
    
    project = relationship("ProjectModel", back_populates="sessions")
    artifacts = relationship("ArtifactModel", back_populates="session", cascade="all, delete-orphan")
    graph_runs = relationship("GraphRunModel", back_populates="session", cascade="all, delete-orphan")

class ArtifactModel(Base):
    """Generated research artifacts (reports, JSON ledgers, LaTeX drafts, HTML)."""
    __tablename__ = "artifacts"
    
    id = Column(String, primary_key=True, index=True)
    session_id = Column(String, ForeignKey("sessions.id"), nullable=False)
    kind = Column(String, nullable=False)  # report, json, html, graph, prompt
    path = Column(String, nullable=False)
    label = Column(String, nullable=False)
    role = Column(String, default="")
    content = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    
    session = relationship("SessionModel", back_populates="artifacts")

class GraphRunModel(Base):
    """Graph loop execution records."""
    __tablename__ = "graph_runs"
    
    id = Column(String, primary_key=True, index=True)
    session_id = Column(String, ForeignKey("sessions.id"), nullable=False)
    iteration_count = Column(Integer, default=0)
    status = Column(String, default="completed")
    execution_time_ms = Column(Float, default=0.0)
    summary = Column(Text, nullable=True)
    state_snapshot = Column(JSON, default=dict)
    created_at = Column(DateTime, default=utcnow)
    
    session = relationship("SessionModel", back_populates="graph_runs")

class PaperCacheModel(Base):
    """Cached paper metadata and full-text extractions in SQLite."""
    __tablename__ = "paper_cache"
    
    id = Column(String, primary_key=True, index=True)
    doi = Column(String, index=True, nullable=True)
    arxiv_id = Column(String, index=True, nullable=True)
    openalex_id = Column(String, index=True, nullable=True)
    title = Column(String, nullable=False)
    abstract = Column(Text, default="")
    authors_json = Column(JSON, default=list)
    year = Column(Integer, nullable=True)
    citation_count = Column(Integer, default=0)
    data_json = Column(JSON, default=dict)
    full_text = Column(Text, nullable=True)
    sections_json = Column(JSON, default=list)
    score = Column(Float, nullable=True)
    score_breakdown_json = Column(JSON, default=dict)
    checklist_json = Column(JSON, default=dict)
    cached_at = Column(DateTime, default=utcnow)

class CitationEdgeModel(Base):
    """Directed citation graph edges stored in SQLite."""
    __tablename__ = "citation_edges"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    source_paper_id = Column(String, index=True, nullable=False)
    target_paper_id = Column(String, index=True, nullable=False)
    created_at = Column(DateTime, default=utcnow)

class UserSettingsModel(Base):
    """User API key settings stored securely in SQLite."""
    __tablename__ = "user_settings"
    
    id = Column(String, primary_key=True, default="default")  # single-row singleton
    provider_id = Column(String, primary_key=True)             # openai / gemini / nvidia / groq / ollama
    api_key = Column(Text, nullable=True)
    base_url = Column(Text, nullable=True)                     # for ollama
    model = Column(String, nullable=True)                      # user-selected model
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

class SystemSettingModel(Base):
    """System-wide configuration, environment variables, and preferences stored in SQLite."""
    __tablename__ = "system_settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)
    category = Column(String, nullable=True, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

class WorkspaceMemoryModel(Base):
    """Structured long-term research memory for workspaces (decisions, hypotheses, constraints, findings)."""
    __tablename__ = "workspace_memories"
    
    id = Column(String, primary_key=True, index=True)
    workspace_id = Column(String, ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False, index=True)
    category = Column(String, nullable=False)  # decision, hypothesis, constraint, finding
    title = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    status = Column(String, default="active")  # active, confirmed, refuted, archived
    provenance_source = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    workspace = relationship("WorkspaceModel", back_populates="memories")


class PaperDocumentModel(Base):
    """Persistent paper entity for RAG and literature indexing."""
    __tablename__ = "papers"

    id = Column(String, primary_key=True, index=True)
    doi = Column(String, index=True, nullable=True)
    arxiv_id = Column(String, index=True, nullable=True)
    title = Column(String, nullable=False)
    authors_json = Column(JSON, default=list)
    abstract = Column(Text, default="")
    page_count = Column(Integer, default=1)
    metadata_json = Column(JSON, default=dict)
    embedding_state = Column(String, nullable=True)  # "full" | "lexical_only" | "partial" | "none"
    embedding_model = Column(String, nullable=True)
    embedding_updated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    chunks = relationship("PaperChunkModel", back_populates="paper", cascade="all, delete-orphan", order_by="PaperChunkModel.chunk_index")


class PaperChunkModel(Base):
    """Section- and page-grounded paper chunk with vector embeddings."""
    __tablename__ = "chunks"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, ForeignKey("papers.id", ondelete="CASCADE"), nullable=False, index=True)
    chunk_index = Column(Integer, nullable=False, index=True)
    content = Column(Text, nullable=False)
    page_number = Column(Integer, nullable=False, index=True)
    section = Column(String, default="General", index=True)
    token_count = Column(Integer, default=0)
    embedding_json = Column(JSON, nullable=True)
    embedding_blob = Column(LargeBinary, nullable=True)
    embedding_model = Column(String, nullable=True)
    embedding_dim = Column(Integer, nullable=True)
    metadata_json = Column(JSON, default=dict)
    created_at = Column(DateTime, default=utcnow)

    paper = relationship("PaperDocumentModel", back_populates="chunks")


class GraphEntityModel(Base):
    """Knowledge graph entities extracted from research papers."""
    __tablename__ = "graph_entities"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, ForeignKey("papers.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String, nullable=False, index=True)
    entity_type = Column(String, nullable=False, index=True)
    description = Column(Text, default="")
    source_chunk_id = Column(String, nullable=True, index=True)
    page_number = Column(Integer, default=1, index=True)
    metadata_json = Column(JSON, default=dict)
    created_at = Column(DateTime, default=utcnow)


class GraphRelationshipModel(Base):
    """Directed knowledge graph relationships linking paper research entities."""
    __tablename__ = "graph_relationships"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, ForeignKey("papers.id", ondelete="CASCADE"), nullable=False, index=True)
    source_entity_id = Column(String, ForeignKey("graph_entities.id", ondelete="CASCADE"), nullable=False, index=True)
    relationship = Column(String, nullable=False, index=True)
    target_entity_id = Column(String, ForeignKey("graph_entities.id", ondelete="CASCADE"), nullable=False, index=True)
    source_chunk_id = Column(String, nullable=True, index=True)
    page_number = Column(Integer, default=1, index=True)
    confidence = Column(Float, default=1.0)
    metadata_json = Column(JSON, default=dict)
    created_at = Column(DateTime, default=utcnow)


class PaperSynthesisModel(Base):
    """Complete synthesized research audit, NeurIPS rubric checklist, and verified claims stored in SQLite."""
    __tablename__ = "paper_syntheses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    paper_id = Column(String, index=True, nullable=False, unique=True)
    title = Column(String, nullable=True)
    score = Column(Float, default=55.0)
    score_breakdown_json = Column(JSON, default=dict)
    rubric_score = Column(Float, default=0.0)
    checklist_json = Column(JSON, default=dict)
    strengths_json = Column(JSON, default=list)
    concerns_json = Column(JSON, default=list)
    follow_up_questions_json = Column(JSON, default=list)
    claims_json = Column(JSON, default=list)
    verdict = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class PaperEvidenceModel(Base):
    """Complete grounded research evidence package stored in SQLite."""
    __tablename__ = "paper_evidence"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, index=True, nullable=False, unique=True)
    title = Column(String, nullable=False)
    thesis = Column(Text, default="")
    plain_summary = Column(Text, default="")
    research_question = Column(Text, default="")
    methods_json = Column(JSON, default=list)
    findings_json = Column(JSON, default=list)
    claims_json = Column(JSON, default=list)
    metrics_json = Column(JSON, default=list)
    glossary_json = Column(JSON, default=list)
    limitations_json = Column(JSON, default=list)
    timeline_json = Column(JSON, default=list)
    page_count = Column(Integer, default=1)
    page_data_json = Column(JSON, default=dict)  # per-page text and dimensions
    reproduction_map_json = Column(JSON, default=dict, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class PaperFigureModel(Base):
    """Extracted figure and table visual assets from research papers."""
    __tablename__ = "paper_figures"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, index=True, nullable=False)
    label = Column(String, nullable=False)  # Figure 1, Table 2
    caption = Column(Text, default="")
    why_it_matters = Column(Text, default="")
    page = Column(Integer, nullable=False)
    asset_type = Column(String, default="figure")  # figure, table, architecture, plot
    image_data_url = Column(Text, nullable=True)  # base64 data URL
    asset_path = Column(String, nullable=True)
    bbox_json = Column(JSON, default=list)
    claim_ids_json = Column(JSON, default=list)
    created_at = Column(DateTime, default=utcnow)


class PaperEvidenceAuditModel(Base):
    """Deterministic excerpt verification and evidence audit metrics stored in SQLite."""
    __tablename__ = "paper_evidence_audits"

    id = Column(String, primary_key=True, index=True)
    paper_id = Column(String, index=True, nullable=False)
    checked_at = Column(String, nullable=False)
    page_count = Column(Integer, default=1)
    total_claims = Column(Integer, default=0)
    verified_claims = Column(Integer, default=0)
    needs_review_claims = Column(Integer, default=0)
    quote_match_rate = Column(Float, default=0.0)
    page_coverage_rate = Column(Float, default=0.0)
    cited_pages_json = Column(JSON, default=list)
    unreached_pages_json = Column(JSON, default=list)
    thin_sections_json = Column(JSON, default=list)
    unlocated_json = Column(JSON, default=list)
    created_at = Column(DateTime, default=utcnow)


class CritiqueSynthesisCacheModel(Base):
    """Persistent SQLite cache for research critique and topic synthesis results."""
    __tablename__ = "critique_synthesis_cache"

    cache_key = Column(String, primary_key=True, index=True)
    operation_type = Column(String, nullable=False, index=True)  # "critique" or "synthesis"
    input_hash = Column(String, nullable=False, index=True)
    result_json = Column(Text, nullable=False)
    model_info = Column(String, default="")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class ChatThreadModel(Base):
    """Persistent research chat thread scoped optionally to a workspace."""
    __tablename__ = "chat_threads"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()), index=True)
    client_id = Column(String, nullable=True, unique=True)
    workspace_id = Column(String, ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True)
    title = Column(String, nullable=False, default="New Chat")
    paper_id = Column(String, nullable=True, index=True)
    system_prompt = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_chat_threads_workspace_updated", "workspace_id", updated_at.desc()),
    )

    workspace = relationship("WorkspaceModel", back_populates="chat_threads")
    messages = relationship(
        "ChatMessageModel",
        back_populates="thread",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ChatMessageModel.id",
    )


class ChatMessageModel(Base):
    """Persistent message belonging to a research chat thread."""
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    thread_id = Column(String, ForeignKey("chat_threads.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String, nullable=False)
    content = Column(Text, nullable=False, default="")
    paper_referenced = Column(String, nullable=True)
    citations_json = Column(JSON, default=list)
    web_sources_json = Column(JSON, default=list)
    mode = Column(String, nullable=True)
    feedback = Column(SmallInteger, nullable=True)
    feedback_comment = Column(Text, nullable=True)
    provider = Column(String, nullable=True)
    model = Column(String, nullable=True)
    prompt_tokens = Column(Integer, nullable=True)
    completion_tokens = Column(Integer, nullable=True)
    latency_ms = Column(Integer, nullable=True)
    first_token_ms = Column(Integer, nullable=True)
    usage_estimated = Column(Boolean, nullable=True)
    created_at = Column(DateTime, default=utcnow)

    thread = relationship("ChatThreadModel", back_populates="messages")


class LibraryPaperModel(Base):
    """Global canonical library paper record shared across workspaces."""
    __tablename__ = "library_papers"

    id = Column(String, primary_key=True, index=True)
    title = Column(String, nullable=False)
    authors_json = Column(JSON, default=list)
    year = Column(Integer, nullable=True)
    doi = Column(String, nullable=True)
    arxiv_id = Column(String, nullable=True)
    abstract = Column(Text, default="")
    url = Column(Text, nullable=True)
    pdf_url = Column(Text, nullable=True)
    origin = Column(String, nullable=False, default="imported")  # uploaded | imported | curated
    is_saved = Column(Boolean, nullable=False, default=False)
    saved_at = Column(DateTime, nullable=True)
    total_pages = Column(Integer, default=1)
    file_hash = Column(String, nullable=True, index=True)
    file_path = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_library_papers_doi", "doi", unique=True),
        Index("ix_library_papers_arxiv_id", "arxiv_id", unique=True),
    )

    workspace_links = relationship(
        "WorkspacePaperModel",
        back_populates="paper",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class WorkspacePaperModel(Base):
    """Many-to-many link associating a global LibraryPaperModel with a WorkspaceModel."""
    __tablename__ = "workspace_papers"

    workspace_id = Column(String, ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    paper_id = Column(String, ForeignKey("library_papers.id", ondelete="CASCADE"), primary_key=True)
    added_at = Column(DateTime, default=utcnow)

    workspace = relationship("WorkspaceModel", back_populates="workspace_papers")
    paper = relationship("LibraryPaperModel", back_populates="workspace_links")


class PaperAliasModel(Base):
    """Maps normalized external/local paper aliases to a single canonical paper_id."""
    __tablename__ = "paper_aliases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    alias_kind = Column(String, nullable=False)  # doi | arxiv | openalex | upload | raw
    alias_value = Column(String, nullable=False)
    paper_id = Column(String, nullable=False, index=True)
    created_at = Column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_paper_aliases_kind_value", "alias_kind", "alias_value", unique=True),
    )


class PaperIngestionModel(Base):
    """Persistent ingestion lifecycle state for every paper (queued -> running -> ready | abstract_only | failed)."""
    __tablename__ = "paper_ingestions"

    paper_id = Column(String, primary_key=True, index=True)
    status = Column(String, nullable=False, default="queued", index=True)  # queued | running | ready | abstract_only | failed
    stage = Column(String, nullable=True)  # resolving | fetching_pdf | parsing | chunking | embedding | storing
    progress = Column(Integer, nullable=False, default=0)  # 0-100
    error_code = Column(String, nullable=True)
    error_message = Column(String(300), nullable=True)
    pdf_source = Column(String, nullable=True)  # upload | library_file | pdf_url | arxiv | open_access
    pdf_url_used = Column(Text, nullable=True)
    file_hash = Column(String, nullable=True, index=True)
    chunk_count = Column(Integer, nullable=False, default=0)
    page_count = Column(Integer, nullable=False, default=0)
    graph_state = Column(String, nullable=True)  # pending | running | done | failed | skipped
    attempts = Column(Integer, nullable=False, default=0)
    requested_by_workspace_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class PaperBM25Model(Base):
    """Persisted precomputed BM25 statistics (zlib-compressed JSON, never pickle) for fast cold starts."""
    __tablename__ = "paper_bm25"

    paper_id = Column(String, primary_key=True, index=True)
    version_hash = Column(String, nullable=False, index=True)
    tokenizer_version = Column(String, nullable=False)
    blob = Column(LargeBinary, nullable=False)
    built_at = Column(DateTime, default=utcnow)


class PaperAnalysisModel(Base):
    """Cached per-paper, per-field structured AI extraction rows for Paper Analysis."""
    __tablename__ = "paper_analyses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    paper_id = Column(String, nullable=False, index=True)  # canonical owner paper_id
    field = Column(String, nullable=False)
    status = Column(String, nullable=False, default="done")  # done | failed
    summary = Column(Text, nullable=True)  # <= 300 chars plain text
    detail = Column(Text, nullable=True)  # markdown with [p.N · Section] tags
    citations_json = Column(JSON, default=list)
    evidence_level = Column(String, nullable=False, default="full_text")  # full_text | abstract_only | title_only
    provider = Column(String, nullable=True)
    model = Column(String, nullable=True)
    error_code = Column(String, nullable=True)
    error_message = Column(String(300), nullable=True)
    analysis_version = Column(Integer, nullable=False, default=1)
    source_fingerprint = Column(String, nullable=False, default="abstract")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ix_paper_analyses_paper_field", "paper_id", "field", unique=True),
    )




