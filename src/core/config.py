from pathlib import Path
from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "Research Copilot"
    app_version: str = "0.1.0"
    debug: bool = False
    
    # Server configuration
    host: str = "0.0.0.0"
    port: int = 8000
    
    # SQLite Database configuration
    data_dir: Path = Path("./data")
    uploads_dir: Path = Path("./data/uploads")
    pdfs_dir: Path = Path("./data/pdfs")
    database_url: str = "sqlite+aiosqlite:///./data/research_copilot.db"
    
    # External API Keys & Endpoints
    openalex_email: Optional[str] = "researcher@example.com"
    openalex_mailto: Optional[str] = None
    openalex_api_key: Optional[str] = None
    semantic_scholar_api_key: Optional[str] = None
    s2_min_interval_s: float = 1.1
    prior_art_deadline_s: float = 25.0
    prior_art_cache_ttl_h: float = 24.0
    novelty_run_deadline_s: float = 420.0
    arxiv_base_url: str = "https://export.arxiv.org/api/query"
    openalex_base_url: str = "https://api.openalex.org"
    europepmc_base_url: str = "https://www.ebi.ac.uk/europepmc/webservices/rest"
    crossref_base_url: str = "https://api.crossref.org"
    
    # LLM Provider Configuration
    default_llm_provider: str = "ollama"
    openrouter_api_key: Optional[str] = None
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    nvidia_api_key: Optional[str] = None
    deepseek_api_key: Optional[str] = None
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "phi4-mini"

    # Embedding & RAG Pipeline Configuration
    embedding_provider: str = "ollama"
    embedding_model: str = "nomic-embed-text"
    embedding_dim: int = 768
    embedding_batch_size: int = 16
    embedding_timeout_read: float = 30.0
    embedding_store_json: bool = True
    rag_top_k: int = 5
    rag_chunk_size: int = 800
    rag_chunk_overlap: int = 150
    rag_index_cache_mb: int = 256
    rag_warm_max_papers: int = 40
    rag_backfill_batch: int = 200

    # Redis Active Paper Cache Configuration
    redis_url: str = "redis://localhost:6379"
    redis_active_paper_ttl: int = 3600
    redis_html_cache_ttl: int = 604800
    redis_enabled: bool = True
    redis_breaker_open_seconds: float = 10.0

    
    # Searqon External Web Research Configuration
    searqon_base_url: str = "http://localhost:7493"
    searqon_timeout: float = 10.0
    web_search_top_k: int = 5
    web_search_cache_ttl: int = 900
    web_search_enabled: bool = True

    # Paper-Drift Sidecar Configuration (Port 7490)
    paper_drift_base_url: str = "http://127.0.0.1:7490"
    paper_drift_enabled: bool = True
    paper_drift_timeout: float = 30.0
    paper_drift_max_chunk_chars: int = 1500

    # Background PDF Ingestion Configuration (Task I3)
    ingest_concurrency: int = 2
    ingest_max_pdf_mb: int = 40
    ingest_max_pages: int = 400
    ingest_job_timeout_s: int = 300
    ingest_fetch_timeout_s: int = 45

    # Paper Analysis extraction mode & per-provider concurrency caps
    analysis_mode: str = "auto"  # auto | single | grouped | per_field
    analysis_concurrency: dict[str, int] = {
        "agy": 2,
        "antigravity": 2,
        "ollama": 1,
        "local": 1,
        "local-openai": 1,
        "vllm": 1,
        "lmstudio": 1,
        "localai": 1,
        "default": 4,
    }

    # Graph & Loop Execution limits
    max_loop_iterations: int = 10
    default_rank_limit: int = 25
    max_rank_limit: int = 100
    default_full_text_top: int = 5
    default_expand_citations: int = 2

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()
# Ensure data directory exists
settings.data_dir.mkdir(parents=True, exist_ok=True)
