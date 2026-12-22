"""
src/core/provider_settings.py
File use: Persistent storage, caching, and hierarchical resolution of LLM provider API keys, base URLs, and models.
- mask_api_key: Masks an API key for safe display.
- invalidate_provider_credentials_cache: Clears the 30s TTL credential cache and 5m model catalog cache (all or per provider_id).
- get_saved_provider_config / get_saved_provider_config_sync: Reads provider settings from SQLite user_settings.
- save_provider_config / delete_provider_config: Persists or removes provider settings and invalidates caches.
- resolve_provider_credentials / resolve_provider_credentials_async / resolve_provider_credentials_sync: Resolves credentials (explicit -> cached SQLite -> env).
"""
from typing import Optional, Dict, Any, Tuple, List
import hashlib
import time
from sqlalchemy import select, delete
from src.core.database import get_db_session
from src.core.models import UserSettingsModel
from src.core.config import settings
from src.core.logger import logger
import os

CREDENTIAL_CACHE_TTL_SECONDS = 30.0
_CREDENTIAL_CACHE: Dict[Tuple[str, str, str, str], Tuple[float, Dict[str, Any]]] = {}

MODEL_CATALOG_CACHE_TTL_SECONDS = 300.0
_MODEL_CATALOG_CACHE: Dict[Tuple[str, str, str], Tuple[float, Dict[str, Any]]] = {}


def hash_api_key(api_key: Optional[str]) -> str:
    """Return a non-reversible SHA-256 digest of an API key for cache keying."""
    return hashlib.sha256((api_key or "").strip().encode("utf-8")).hexdigest()


def _credential_cache_key(
    provider_id: str,
    explicit_key: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
) -> Tuple[str, str, str, str]:
    """Shared cache key for both async and sync provider credential resolution."""
    return (
        (provider_id or "gemini").lower().strip(),
        (explicit_key or "").strip(),
        (explicit_model or "").strip(),
        (explicit_base_url or "").strip(),
    )


def invalidate_provider_credentials_cache(provider_id: Optional[str] = None) -> None:
    """Invalidate cached resolved provider credentials and live model catalogs (all or per provider_id)."""
    if provider_id is None:
        _CREDENTIAL_CACHE.clear()
        _MODEL_CATALOG_CACHE.clear()
        return
    target = provider_id.lower().strip()
    for k in [key for key in list(_CREDENTIAL_CACHE.keys()) if key[0] == target]:
        _CREDENTIAL_CACHE.pop(k, None)
    for k in [key for key in list(_MODEL_CATALOG_CACHE.keys()) if key[0] == target]:
        _MODEL_CATALOG_CACHE.pop(k, None)


def mask_api_key(key: Optional[str]) -> Optional[str]:
    """Return a masked representation of an API key for safe UI display."""
    if not key:
        return None
    key_str = key.strip()
    if len(key_str) <= 10:
        return "***"
    return f"{key_str[:6]}...{key_str[-4:]}"


def get_saved_provider_config_sync(provider_id: str, db_path: str = "./data/research_copilot.db") -> Optional[Dict[str, Any]]:
    """Synchronously retrieve saved API key, model, and base_url from SQLite user_settings table."""
    p_id = (provider_id or "").lower().strip()
    try:
        import sqlite3
        if not os.path.exists(db_path):
            return None
        with sqlite3.connect(db_path, timeout=5.0) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT provider_id, api_key, base_url, model FROM user_settings WHERE id = 'default' AND provider_id = ?",
                (p_id,),
            )
            row = c.fetchone()
            if row:
                return {
                    "provider_id": row[0],
                    "api_key": row[1],
                    "base_url": row[2],
                    "model": row[3],
                    "api_key_masked": mask_api_key(row[1]),
                    "has_key": bool(row[1]),
                }
    except Exception as e:
        logger.warning("[ProviderSettings] Failed synchronous SQLite settings read for '%s': %s", p_id, e)
    return None


async def get_saved_provider_config(provider_id: str) -> Optional[Dict[str, Any]]:
    """Retrieve saved API key, model, and base_url from SQLite user_settings table."""
    p_id = (provider_id or "").lower().strip()
    try:
        async with get_db_session() as session:
            stmt = select(UserSettingsModel).where(
                UserSettingsModel.id == "default",
                UserSettingsModel.provider_id == p_id,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row:
                return {
                    "provider_id": row.provider_id,
                    "api_key": row.api_key,
                    "base_url": row.base_url,
                    "model": row.model,
                    "api_key_masked": mask_api_key(row.api_key),
                    "has_key": bool(row.api_key),
                }
    except Exception as e:
        logger.warning("[ProviderSettings] Failed reading SQLite settings for '%s': %s", p_id, e)
    return None


DEFAULT_PROVIDER_MODELS = {
    "gemini": "gemini-2.5-flash",
    "groq": "qwen/qwen3.8-27b",
    "ollama": "phi4-mini",
    "vllm": "meta-llama/Llama-3.1-8B-Instruct",
    "lmstudio": "local-model",
    "openrouter": "anthropic/claude-3.5-sonnet",
    "openai": "gpt-4o",
    "nvidia": "meta/llama-3.3-70b-instruct",
    "deepseek": "deepseek-chat",
    "agy": "gemini-4-hydrogen-medium",
    "antigravity": "gemini-4-hydrogen-medium",
}

PROVIDER_STATIC_MODELS: Dict[str, List[str]] = {
    "gemini": [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
        "gemini-2.0-flash-lite",
    ],
    "vllm": ["meta-llama/Llama-3.1-8B-Instruct"],
    "lmstudio": ["local-model"],
}


async def save_provider_config(
    provider_id: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Save or update API key, base_url, or model in SQLite user_settings table."""
    p_id = (provider_id or "").lower().strip()
    default_model = DEFAULT_PROVIDER_MODELS.get(p_id)
    clean_model = model.strip() if (model and model.strip()) else None

    try:
        async with get_db_session() as session:
            stmt = select(UserSettingsModel).where(
                UserSettingsModel.id == "default",
                UserSettingsModel.provider_id == p_id,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row:
                if api_key is not None:
                    row.api_key = api_key.strip() if api_key else None
                if base_url is not None:
                    row.base_url = base_url.strip() if base_url else None
                if clean_model is not None:
                    row.model = clean_model
                elif not row.model and default_model:
                    row.model = default_model
            else:
                row = UserSettingsModel(
                    id="default",
                    provider_id=p_id,
                    api_key=api_key.strip() if api_key else None,
                    base_url=base_url.strip() if base_url else None,
                    model=clean_model or default_model,
                )
                session.add(row)
            await session.commit()
            invalidate_provider_credentials_cache(p_id)
            logger.info("✅ [ProviderSettings] Successfully saved settings for '%s' to SQLite DB (model: %s)", p_id, row.model)
            return {
                "success": True,
                "provider_id": p_id,
                "has_key": bool(row.api_key or (p_id == "ollama" and row.base_url) or p_id in ("agy", "antigravity")),
                "api_key_masked": mask_api_key(row.api_key),
                "base_url": row.base_url,
                "model": row.model,
            }
    except Exception as e:
        logger.error("❌ [ProviderSettings] Error saving settings for '%s' to SQLite: %s", p_id, e)
        return {"success": False, "error": str(e), "provider_id": p_id}


async def delete_provider_config(provider_id: str) -> bool:
    """Delete provider settings from SQLite user_settings table."""
    p_id = (provider_id or "").lower().strip()
    try:
        async with get_db_session() as session:
            stmt = delete(UserSettingsModel).where(
                UserSettingsModel.id == "default",
                UserSettingsModel.provider_id == p_id,
            )
            await session.execute(stmt)
            await session.commit()
            invalidate_provider_credentials_cache(p_id)
            logger.info("🗑️ [ProviderSettings] Deleted settings for '%s' from SQLite DB", p_id)
            return True
    except Exception as e:
        logger.warning("[ProviderSettings] Failed deleting settings for '%s': %s", p_id, e)
        return False


async def resolve_provider_credentials(
    provider_id: str,
    explicit_key: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Hierarchically resolves credentials for a provider:
    1. Explicit values passed in the immediate request
    2. Stored persistent values in SQLite DB (user_settings table)
    3. Environment variables / settings config
    """
    p_id = (provider_id or "gemini").lower().strip()
    cache_key = _credential_cache_key(p_id, explicit_key, explicit_model, explicit_base_url)
    now = time.monotonic()
    cached = _CREDENTIAL_CACHE.get(cache_key)
    if cached and (now - cached[0]) < CREDENTIAL_CACHE_TTL_SECONDS:
        return dict(cached[1])

    db_config = await get_saved_provider_config(p_id) or {}

    # 1. Resolve API Key
    resolved_key = (explicit_key or "").strip()
    key_source = "request"
    if not resolved_key and db_config.get("api_key"):
        resolved_key = db_config["api_key"]
        key_source = "sqlite"
    if not resolved_key:
        if p_id == "gemini":
            resolved_key = settings.gemini_api_key or os.getenv("GEMINI_API_KEY", "")
        elif p_id == "groq":
            resolved_key = (
                settings.groq_api_key
                or os.getenv("GROQ_API_KEY", "")
                or os.getenv("grok_API", "")
                or os.getenv("GROK_API", "")
            )
        elif p_id == "openrouter":
            resolved_key = settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "")
        elif p_id == "openai":
            resolved_key = settings.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        elif p_id == "nvidia":
            resolved_key = getattr(settings, "nvidia_api_key", None) or os.getenv("NVIDIA_API_KEY", "")
        elif p_id == "deepseek":
            resolved_key = getattr(settings, "deepseek_api_key", None) or os.getenv("DEEPSEEK_API_KEY", "")
        if resolved_key:
            key_source = "env"

    # 2. Resolve Base URL
    resolved_base_url = (explicit_base_url or "").strip()
    if not resolved_base_url and db_config.get("base_url"):
        resolved_base_url = db_config["base_url"]
    if not resolved_base_url:
        if p_id == "ollama":
            resolved_base_url = settings.ollama_base_url or "http://localhost:11434"
        elif p_id == "openrouter":
            resolved_base_url = "https://openrouter.ai/api/v1"
        elif p_id == "openai":
            resolved_base_url = "https://api.openai.com/v1"
        elif p_id == "nvidia":
            resolved_base_url = "https://integrate.api.nvidia.com/v1"
        elif p_id == "deepseek":
            resolved_base_url = getattr(settings, "deepseek_base_url", None) or "https://api.deepseek.com"

    # 3. Resolve Model: strictly respect user's explicit model or stored DB model
    resolved_model = (explicit_model or "").strip()
    if not resolved_model and db_config.get("model"):
        resolved_model = db_config["model"]

    result_dict = {
        "provider_id": p_id,
        "api_key": resolved_key,
        "key_source": key_source if resolved_key else "none",
        "has_key": bool(resolved_key or (p_id == "ollama" and resolved_base_url) or p_id in ("agy", "antigravity")),
        "api_key_masked": mask_api_key(resolved_key),
        "base_url": resolved_base_url,
        "model": resolved_model,
        "stored_in_db": bool(db_config.get("api_key") or db_config.get("base_url") or db_config.get("model")),
    }
    _CREDENTIAL_CACHE[cache_key] = (time.monotonic(), dict(result_dict))
    return result_dict


async def resolve_provider_credentials_async(
    provider_id: str,
    explicit_key: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Explicitly named async credential resolver (non-blocking, 30s TTL cached)."""
    return await resolve_provider_credentials(
        provider_id=provider_id,
        explicit_key=explicit_key,
        explicit_model=explicit_model,
        explicit_base_url=explicit_base_url,
    )


def resolve_provider_credentials_sync(
    provider_id: str,
    explicit_key: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
    db_path: str = "./data/research_copilot.db",
) -> Dict[str, Any]:
    """
    Synchronously resolves credentials for a provider:
    1. Explicit values passed in the immediate request
    2. Stored persistent values in SQLite DB (user_settings table)
    3. Environment variables / settings config
    """
    p_id = (provider_id or "gemini").lower().strip()
    use_shared_cache = db_path == "./data/research_copilot.db"
    cache_key = _credential_cache_key(p_id, explicit_key, explicit_model, explicit_base_url)
    if use_shared_cache:
        cached = _CREDENTIAL_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < CREDENTIAL_CACHE_TTL_SECONDS:
            return dict(cached[1])

    db_config = get_saved_provider_config_sync(p_id, db_path=db_path) or {}

    # 1. Resolve API Key
    resolved_key = (explicit_key or "").strip()
    key_source = "request"
    if not resolved_key and db_config.get("api_key"):
        resolved_key = db_config["api_key"]
        key_source = "sqlite"
    if not resolved_key:
        if p_id == "gemini":
            resolved_key = settings.gemini_api_key or os.getenv("GEMINI_API_KEY", "")
        elif p_id == "groq":
            resolved_key = (
                settings.groq_api_key
                or os.getenv("GROQ_API_KEY", "")
                or os.getenv("grok_API", "")
                or os.getenv("GROK_API", "")
            )
        elif p_id == "openrouter":
            resolved_key = settings.openrouter_api_key or os.getenv("OPENROUTER_API_KEY", "")
        elif p_id == "openai":
            resolved_key = settings.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        elif p_id == "nvidia":
            resolved_key = getattr(settings, "nvidia_api_key", None) or os.getenv("NVIDIA_API_KEY", "")
        elif p_id == "deepseek":
            resolved_key = getattr(settings, "deepseek_api_key", None) or os.getenv("DEEPSEEK_API_KEY", "")
        if resolved_key:
            key_source = "env"

    # 2. Resolve Base URL
    resolved_base_url = (explicit_base_url or "").strip()
    if not resolved_base_url and db_config.get("base_url"):
        resolved_base_url = db_config["base_url"]
    if not resolved_base_url:
        if p_id == "ollama":
            resolved_base_url = settings.ollama_base_url or "http://localhost:11434"
        elif p_id == "openrouter":
            resolved_base_url = "https://openrouter.ai/api/v1"
        elif p_id == "openai":
            resolved_base_url = "https://api.openai.com/v1"
        elif p_id == "nvidia":
            resolved_base_url = "https://integrate.api.nvidia.com/v1"
        elif p_id == "deepseek":
            resolved_base_url = getattr(settings, "deepseek_base_url", None) or "https://api.deepseek.com"

    # 3. Resolve Model: strictly respect user's explicit model or stored DB model
    resolved_model = (explicit_model or "").strip()
    if not resolved_model and db_config.get("model"):
        resolved_model = db_config["model"]

    result_dict = {
        "provider_id": p_id,
        "api_key": resolved_key,
        "key_source": key_source if resolved_key else "none",
        "has_key": bool(resolved_key or (p_id == "ollama" and resolved_base_url) or p_id in ("agy", "antigravity")),
        "api_key_masked": mask_api_key(resolved_key),
        "base_url": resolved_base_url,
        "model": resolved_model,
        "stored_in_db": bool(db_config.get("api_key") or db_config.get("base_url") or db_config.get("model")),
    }
    if use_shared_cache:
        _CREDENTIAL_CACHE[cache_key] = (time.monotonic(), dict(result_dict))
    return result_dict


async def resolve_provider_credentials_async(
    provider_id: str,
    explicit_key: Optional[str] = None,
    explicit_model: Optional[str] = None,
    explicit_base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Explicitly named async credential resolver (non-blocking, 30s TTL cached)."""
    return await resolve_provider_credentials(
        provider_id=provider_id,
        explicit_key=explicit_key,
        explicit_model=explicit_model,
        explicit_base_url=explicit_base_url,
    )
