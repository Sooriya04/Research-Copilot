"""
src/api/routes_settings.py
File use: Settings API for storing/retrieving provider API keys in SQLite, listing per-provider models, and testing live connectivity.
- get_providers (GET /api/v1/settings/providers): Lists known and custom providers with masked keys and configured status.
- save_provider (POST /api/v1/settings/providers): Persists provider credentials and invalidates credential/model caches.
- delete_provider (DELETE /api/v1/settings/providers/{provider_id}): Deletes provider credentials and invalidates caches.
- list_provider_models (GET /api/v1/settings/providers/{provider_id}/models): Returns normalized live/static/fallback model catalogs with 5m cache and single-flight locking.
- test_provider_connection_endpoint (POST /api/v1/settings/test-connection): Tests live provider connectivity.
"""
import asyncio
import time
from typing import Optional, Dict, Any, List
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

from src.chat.budget import get_context_window_with_source
from src.chat.errors import classify_provider_exception
from src.core.database import get_db
from src.core.models import UserSettingsModel
from src.core.logger import logger
from src.core.config import settings
from src.core.provider_settings import (
    resolve_provider_credentials,
    resolve_provider_credentials_async,
    invalidate_provider_credentials_cache,
    hash_api_key,
    mask_api_key,
    DEFAULT_PROVIDER_MODELS,
    PROVIDER_STATIC_MODELS,
    MODEL_CATALOG_CACHE_TTL_SECONDS,
    _MODEL_CATALOG_CACHE,
)
from src.providers.factory import get_llm_provider_async, get_provider_capabilities, instantiate_llm_provider
from src.providers.gemini import GeminiFlashLiteProvider
from src.providers.groq import GroqProvider
from src.providers.llm import LocalOllamaProvider
from src.providers.openrouter import OpenRouterProvider
from src.providers.deepseek import DeepSeekProvider

from src.core.system_settings import (
    get_all_system_settings,
    save_system_settings,
)

router = APIRouter(prefix="/api/v1/settings", tags=["Settings"])

KNOWN_PROVIDERS = ["openai", "gemini", "nvidia", "deepseek", "groq", "ollama", "vllm", "lmstudio", "openrouter", "agy"]
LOCAL_NO_KEY_PROVIDERS = {"ollama", "vllm", "lmstudio", "localai", "local-openai", "local", "agy", "antigravity"}
PROVIDER_MODELS_TIMEOUT_SECONDS = 8.0
MAX_CATALOG_MODELS = 200
_MODEL_CATALOG_LOCKS: Dict[str, asyncio.Lock] = {}


class ProviderConfig(BaseModel):
    provider_id: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None


class TestConnectionRequest(BaseModel):
    provider_id: str
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None


@router.get("/providers")
async def get_providers(db: AsyncSession = Depends(get_db)):
    """Retrieve all provider settings, merging SQLite stored records and .env defaults."""
    result = await db.execute(select(UserSettingsModel))
    rows = result.scalars().all()
    sqlite_map = {row.provider_id: row for row in rows}

    out: List[Dict[str, Any]] = []
    seen = set()

    # 1. Process all known providers
    for p_id in KNOWN_PROVIDERS:
        seen.add(p_id)
        row = sqlite_map.get(p_id)
        creds = await resolve_provider_credentials(p_id)
        default_model = DEFAULT_PROVIDER_MODELS.get(p_id)
        effective_model = (row.model if row and row.model else None) or creds.get("model") or default_model
        effective_base_url = (row.base_url if row and row.base_url else None) or creds.get("base_url")
        is_stored = bool(row and (row.api_key or row.base_url or row.model))
        has_key = bool((row and row.api_key) or creds.get("has_key") or (p_id == "ollama" and effective_base_url) or p_id in ("agy", "antigravity"))

        out.append({
            "provider_id": p_id,
            "api_key_masked": mask_api_key(row.api_key) if (row and row.api_key) else creds.get("api_key_masked"),
            "base_url": effective_base_url,
            "model": effective_model,
            "has_key": has_key,
            "configured": has_key,
            "stored_in_db": is_stored,
            "key_source": "sqlite" if (row and row.api_key) else creds.get("key_source", "none"),
            "capabilities": get_provider_capabilities(p_id),
        })

    # 2. Append any custom user-added providers
    for row in rows:
        if row.provider_id not in seen:
            has_custom_key = bool(row.api_key or row.base_url)
            out.append({
                "provider_id": row.provider_id,
                "api_key_masked": mask_api_key(row.api_key),
                "base_url": row.base_url,
                "model": row.model,
                "has_key": has_custom_key,
                "configured": has_custom_key,
                "stored_in_db": True,
                "key_source": "sqlite",
                "capabilities": get_provider_capabilities(row.provider_id),
            })

    return {"providers": out}


@router.post("/providers")
async def save_provider(config: ProviderConfig, db: AsyncSession = Depends(get_db)):
    p_id = config.provider_id.lower().strip()
    result = await db.execute(
        select(UserSettingsModel).where(
            UserSettingsModel.id == "default",
            UserSettingsModel.provider_id == p_id,
        )
    )
    row = result.scalar_one_or_none()
    default_model = DEFAULT_PROVIDER_MODELS.get(p_id)
    clean_model = config.model.strip() if (config.model and config.model.strip()) else None

    if row:
        if config.api_key is not None:
            row.api_key = config.api_key.strip() if config.api_key else None
        if config.base_url is not None:
            row.base_url = config.base_url.strip() if config.base_url else None
        if clean_model is not None:
            row.model = clean_model
        elif not row.model and default_model:
            row.model = default_model
    else:
        row = UserSettingsModel(
            id="default",
            provider_id=p_id,
            api_key=config.api_key.strip() if config.api_key else None,
            base_url=config.base_url.strip() if config.base_url else None,
            model=clean_model or default_model,
        )
        db.add(row)
    await db.commit()
    invalidate_provider_credentials_cache(p_id)
    logger.info("Saved settings for provider: %s (model: %s)", p_id, row.model)
    return {"ok": True, "provider_id": p_id, "model": row.model}


@router.delete("/providers/{provider_id}")
async def delete_provider(provider_id: str, db: AsyncSession = Depends(get_db)):
    p_id = provider_id.lower().strip()
    await db.execute(
        delete(UserSettingsModel).where(
            UserSettingsModel.id == "default",
            UserSettingsModel.provider_id == p_id,
        )
    )
    await db.commit()
    invalidate_provider_credentials_cache(p_id)
    logger.info("Deleted settings for provider: %s", p_id)
    return {"ok": True}


def _normalize_catalog_models(
    raw_items: List[Any],
    default_model: str,
    *,
    cap: int = MAX_CATALOG_MODELS,
) -> List[Dict[str, Any]]:
    """Normalize, deduplicate, sort alphabetically, place default_model first, and cap."""
    seen: set[str] = set()
    ids: List[str] = []
    for item in raw_items or []:
        mid = item if isinstance(item, str) else (item.get("id") or item.get("name") if isinstance(item, dict) else "")
        mid = str(mid or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        ids.append(mid)

    clean_default = (default_model or "").strip()
    others = sorted((m for m in ids if m != clean_default), key=str.lower)
    ordered = ([clean_default] + others) if clean_default else others
    ordered = ordered[:cap]
    return [
        {"id": mid, "name": mid, "is_default": bool(clean_default and mid == clean_default)}
        for mid in ordered
    ]


def _attach_capabilities_and_windows(
    payload: Dict[str, Any],
    provider_id: str,
    provider_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Attach live response-time capabilities and context_window/window_source to model rows."""
    models = []
    for item in payload.get("models") or []:
        mid = item.get("id") or item.get("name") or ""
        ctx_win, win_src = get_context_window_with_source(provider_id, mid, provider_config)
        models.append({
            **item,
            "context_window": ctx_win,
            "window_source": win_src,
        })
    return {
        **payload,
        "models": models,
        "capabilities": get_provider_capabilities(provider_id),
    }


@router.get("/providers/{provider_id}/models")
async def list_provider_models(
    provider_id: str,
    refresh: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
):
    """Return normalized available models for a provider (live, static, or fallback), with 5m cache and single-flight lock."""
    p_id = (provider_id or "").lower().strip()
    is_known = p_id in KNOWN_PROVIDERS or p_id in LOCAL_NO_KEY_PROVIDERS
    if not is_known:
        custom_row = (
            await db.execute(
                select(UserSettingsModel).where(UserSettingsModel.provider_id == p_id)
            )
        ).scalar_one_or_none()
        if custom_row is None:
            return JSONResponse(
                status_code=404,
                content={"error": {"code": "unknown_provider", "message": f"Unknown provider '{p_id}'."}},
            )

    creds = await resolve_provider_credentials_async(p_id)
    default_model = (creds.get("model") or DEFAULT_PROVIDER_MODELS.get(p_id) or "").strip()
    fallback_models = _normalize_catalog_models([default_model] if default_model else [], default_model)

    # Cloud provider without API key -> do not call upstream
    if p_id not in LOCAL_NO_KEY_PROVIDERS and not creds.get("api_key"):
        return _attach_capabilities_and_windows(
            {
                "provider": p_id,
                "models": fallback_models,
                "source": "fallback",
                "error": {"code": "bad_key", "message": f"No API key configured for {p_id}"},
            },
            p_id,
            creds,
        )

    cache_key = (p_id, (creds.get("base_url") or "").strip(), hash_api_key(creds.get("api_key")))
    if not refresh:
        cached = _MODEL_CATALOG_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < MODEL_CATALOG_CACHE_TTL_SECONDS:
            return _attach_capabilities_and_windows(cached[1], p_id, creds)

    lock = _MODEL_CATALOG_LOCKS.setdefault(p_id, asyncio.Lock())
    async with lock:
        if not refresh:
            cached = _MODEL_CATALOG_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < MODEL_CATALOG_CACHE_TTL_SECONDS:
                return _attach_capabilities_and_windows(cached[1], p_id, creds)

        try:
            provider = await get_llm_provider_async(provider_name=p_id)
        except Exception as exc:
            chat_err = classify_provider_exception(exc, p_id)
            return _attach_capabilities_and_windows(
                {
                    "provider": p_id,
                    "models": fallback_models,
                    "source": "fallback",
                    "error": {"code": chat_err.code.value, "message": chat_err.message},
                },
                p_id,
                creds,
            )

        if not hasattr(provider, "list_models") or not callable(getattr(provider, "list_models")):
            static_ids = list(PROVIDER_STATIC_MODELS.get(p_id) or ([default_model] if default_model else []))
            return _attach_capabilities_and_windows(
                {
                    "provider": p_id,
                    "models": _normalize_catalog_models(static_ids, default_model),
                    "source": "static",
                    "error": None,
                },
                p_id,
                creds,
            )

        try:
            raw_models = await asyncio.wait_for(
                provider.list_models(),
                timeout=PROVIDER_MODELS_TIMEOUT_SECONDS,
            )
            normalized = _normalize_catalog_models(list(raw_models or []), default_model)
            payload = {
                "provider": p_id,
                "models": normalized,
                "source": "live",
                "error": None,
            }
            _MODEL_CATALOG_CACHE[cache_key] = (time.monotonic(), payload)
            return _attach_capabilities_and_windows(payload, p_id, creds)
        except Exception as exc:
            chat_err = classify_provider_exception(exc, p_id)
            return _attach_capabilities_and_windows(
                {
                    "provider": p_id,
                    "models": fallback_models,
                    "source": "fallback",
                    "error": {"code": chat_err.code.value, "message": chat_err.message},
                },
                p_id,
                creds,
            )


# ---------------------------------------------------------------------------
# Provider Connection Testing
# ---------------------------------------------------------------------------

async def _test_openai(api_key: str, base_url: str = "", model: str = "") -> Dict[str, Any]:
    target_model = (model or "").strip()
    if not target_model:
        return {"success": False, "latency_ms": 0.0, "error": "No OpenAI model specified. Please configure a model name in Settings.", "model": ""}
    if not api_key:
        return {"success": False, "latency_ms": 0.0, "error": "OpenAI API key is missing.", "model": target_model}
    start = time.perf_counter()
    url = (base_url or "https://api.openai.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": target_model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{url}/chat/completions", headers=headers, json=payload)
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code == 200:
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"Connected & verified OpenAI model '{target_model}'",
                    "model": target_model,
                }
            elif resp.status_code == 401:
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": "Authentication failed: Invalid OpenAI API key (HTTP 401).",
                    "model": target_model,
                }
            else:
                err_msg = resp.text[:120]
                try:
                    err_msg = resp.json().get("error", {}).get("message") or err_msg
                except Exception:
                    pass
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": f"OpenAI model '{target_model}' check failed: {err_msg}",
                    "model": target_model,
                }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {"success": False, "latency_ms": latency, "error": f"Failed reaching OpenAI: {str(e)}", "model": target_model}


async def _test_nvidia(api_key: str, base_url: str = "", model: str = "") -> Dict[str, Any]:
    target_model = (model or "").strip()
    if not target_model:
        return {"success": False, "latency_ms": 0.0, "error": "No NVIDIA NIM model specified. Please configure a model name in Settings.", "model": ""}
    if not api_key:
        return {"success": False, "latency_ms": 0.0, "error": "NVIDIA API key is missing.", "model": target_model}
    start = time.perf_counter()
    url = (base_url or "https://integrate.api.nvidia.com/v1").rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": target_model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{url}/chat/completions", headers=headers, json=payload)
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code == 200:
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"Connected & verified NVIDIA NIM model '{target_model}'",
                    "model": target_model,
                }
            elif resp.status_code == 401:
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": "Authentication failed: Invalid NVIDIA API key (HTTP 401).",
                    "model": target_model,
                }
            else:
                err_msg = resp.text[:120]
                try:
                    err_msg = resp.json().get("error", {}).get("message") or err_msg
                except Exception:
                    pass
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": f"NVIDIA model '{target_model}' check failed: {err_msg}",
                    "model": target_model,
                }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {"success": False, "latency_ms": latency, "error": f"Failed reaching NVIDIA NIM: {str(e)}", "model": target_model}


@router.post("/test-connection")
async def test_provider_connection_endpoint(req: TestConnectionRequest):
    """Test connectivity to any configured provider and measure round-trip latency."""
    p_id = req.provider_id.lower().strip()
    logger.info("📡 [SettingsAPI] Testing connection for provider '%s' with model '%s'...", p_id, req.model)

    creds = await resolve_provider_credentials(
        provider_id=p_id,
        explicit_key=req.api_key,
        explicit_model=req.model,
        explicit_base_url=req.base_url,
    )
    api_key = creds.get("api_key") or ""
    base_url = creds.get("base_url") or ""
    model = (req.model or creds.get("model") or "").strip()

    if p_id == "openai":
        res = await _test_openai(api_key=api_key, base_url=base_url, model=model)
    elif p_id == "nvidia":
        res = await _test_nvidia(api_key=api_key, base_url=base_url, model=model)
    elif p_id in ("gemini", "groq", "ollama", "vllm", "lmstudio", "local", "localai", "local-openai", "openrouter", "deepseek", "agy", "antigravity"):
        from src.providers.factory import instantiate_llm_provider
        prov = instantiate_llm_provider(p_id, api_key=api_key, model=model, base_url=base_url)
        res = await prov.test_connection(model=model)
    else:
        res = {
            "success": False,
            "latency_ms": 0.0,
            "error": f"Unsupported provider: '{p_id}'",
        }

    res["provider_id"] = p_id
    res["key_source"] = creds["key_source"]
    res["stored_in_db"] = creds["stored_in_db"]
    res["model"] = model
    return res


# ---------------------------------------------------------------------------
# System Settings & External Services Endpoints
# ---------------------------------------------------------------------------

class SystemSettingsUpdateRequest(BaseModel):
    settings: Dict[str, Any]


class TestServiceRequest(BaseModel):
    service_id: str
    target_url: Optional[str] = None
    api_key: Optional[str] = None
    email: Optional[str] = None


@router.get("/system")
async def get_system_settings_endpoint():
    """Retrieve all environment and system-level configuration parameters."""
    return await get_all_system_settings()


@router.post("/system")
async def save_system_settings_endpoint(req: SystemSettingsUpdateRequest):
    """Save batch updates to system settings in SQLite and update runtime config."""
    result = await save_system_settings(req.settings)
    refreshed = await get_all_system_settings()
    return {"ok": True, "saved_count": result.get("saved_count", 0), "data": refreshed}


async def _test_redis_service(url: str) -> Dict[str, Any]:
    start = time.perf_counter()
    try:
        import redis.asyncio as aioredis
        client = aioredis.from_url(
            url,
            decode_responses=True,
            socket_timeout=3.0,
            socket_connect_timeout=3.0,
        )
        await client.ping()
        await client.aclose()
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": True,
            "latency_ms": latency,
            "message": f"Redis ping successful (PONG received in {latency} ms)",
        }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": False,
            "latency_ms": latency,
            "error": f"Failed reaching Redis at '{url}': {str(e)}",
        }


async def _test_paper_drift_service(url: str) -> Dict[str, Any]:
    start = time.perf_counter()
    target = (url or getattr(settings, "paper_drift_base_url", "http://127.0.0.1:7490")).rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(f"{target}/api/health")
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code == 200:
                data = resp.json()
                ver = data.get("version", "0.1.6")
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"paper-drift daemon responsive (v{ver}, HTTP 200 in {latency} ms)",
                }
            return {
                "success": False,
                "latency_ms": latency,
                "error": f"paper-drift responded with HTTP {resp.status_code}",
            }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": False,
            "latency_ms": latency,
            "error": f"paper-drift unreachable at {target}: {str(e)}",
        }


async def _test_searqon_service(url: str) -> Dict[str, Any]:
    start = time.perf_counter()
    target = (url or "http://localhost:7493").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(f"{target}/health")
            if resp.status_code not in (200, 404):
                resp = await client.get(f"{target}/")
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code in (200, 404):
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"Searqon endpoint responsive (HTTP {resp.status_code} in {latency} ms)",
                }
            return {
                "success": False,
                "latency_ms": latency,
                "error": f"Searqon responded with HTTP {resp.status_code}",
            }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": False,
            "latency_ms": latency,
            "error": f"Searqon unreachable at {target}: {str(e)}",
        }


async def _test_semantic_scholar_service(api_key: Optional[str]) -> Dict[str, Any]:
    start = time.perf_counter()
    headers = {"User-Agent": "ResearchCopilot/2.0"}
    if api_key and api_key.strip():
        headers["x-api-key"] = api_key.strip()
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            # Query standard Transformer paper
            resp = await client.get(
                "https://api.semanticscholar.org/graph/v1/paper/ARXIV:1706.03762?fields=title",
                headers=headers,
            )
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code == 200:
                has_k = bool(api_key and api_key.strip())
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"Semantic Scholar reachable & verified ({'API Key active' if has_k else 'Public pool'} in {latency} ms)",
                }
            elif resp.status_code in (401, 403):
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": f"Semantic Scholar returned HTTP {resp.status_code} (Invalid API key)",
                }
            elif resp.status_code == 429:
                return {
                    "success": False,
                    "latency_ms": latency,
                    "error": "Semantic Scholar rate-limited (HTTP 429)",
                }
            return {
                "success": False,
                "latency_ms": latency,
                "error": f"Semantic Scholar responded with status HTTP {resp.status_code}",
            }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": False,
            "latency_ms": latency,
            "error": f"Semantic Scholar connection error: {str(e)}",
        }


async def _test_openalex_service(email: Optional[str], api_key: Optional[str]) -> Dict[str, Any]:
    start = time.perf_counter()
    params = {}
    headers = {"User-Agent": "ResearchCopilot/2.0"}
    if email and email.strip():
        params["mailto"] = email.strip()
    if api_key and api_key.strip():
        params["api_key"] = api_key.strip()
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(
                "https://api.openalex.org/works/W2741809807",
                params=params,
                headers=headers,
            )
            latency = round((time.perf_counter() - start) * 1000, 2)
            if resp.status_code == 200:
                return {
                    "success": True,
                    "latency_ms": latency,
                    "message": f"OpenAlex API verified (Polite pool active in {latency} ms)",
                }
            return {
                "success": False,
                "latency_ms": latency,
                "error": f"OpenAlex responded with status HTTP {resp.status_code}",
            }
    except Exception as e:
        latency = round((time.perf_counter() - start) * 1000, 2)
        return {
            "success": False,
            "latency_ms": latency,
            "error": f"OpenAlex connection error: {str(e)}",
        }


@router.post("/test-service")
async def test_service_connection_endpoint(req: TestServiceRequest):
    """Test connectivity to external infrastructure or academic services."""
    s_id = req.service_id.lower().strip()
    logger.info("📡 [SettingsAPI] Testing service connection for '%s'...", s_id)

    if s_id == "redis":
        url = req.target_url or getattr(settings, "redis_url", "redis://localhost:6379")
        res = await _test_redis_service(url)
    elif s_id == "searqon":
        url = req.target_url or getattr(settings, "searqon_base_url", "http://localhost:7493")
        res = await _test_searqon_service(url)
    elif s_id in ("paper_drift", "paper-drift"):
        url = req.target_url or getattr(settings, "paper_drift_base_url", "http://127.0.0.1:7490")
        res = await _test_paper_drift_service(url)
    elif s_id == "semantic_scholar":
        key = req.api_key or getattr(settings, "semantic_scholar_api_key", None)
        res = await _test_semantic_scholar_service(key)
    elif s_id == "openalex":
        em = req.email or getattr(settings, "openalex_email", None)
        key = req.api_key or getattr(settings, "openalex_api_key", None)
        res = await _test_openalex_service(em, key)
    else:
        res = {
            "success": False,
            "latency_ms": 0.0,
            "error": f"Unknown service: '{s_id}'",
        }

    res["service_id"] = s_id
    return res

