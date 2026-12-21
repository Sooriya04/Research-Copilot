"""
src/providers/factory.py
File use: LLM provider factory supporting both synchronous and async non-blocking credential resolution.
- instantiate_llm_provider: Instantiates a BaseLLMProvider from already-resolved credentials.
- get_llm_provider: Synchronous factory using resolve_provider_credentials_sync.
- get_llm_provider_async: Async non-blocking factory using resolve_provider_credentials_async (safe on FastAPI event loop).
"""

from src.core.config import settings
from src.providers.base import BaseLLMProvider
from src.providers.llm import LocalOllamaProvider, OpenRouterProvider
from src.providers.nvidia import NvidiaProvider
from src.providers.groq import GroqProvider
from src.providers.deepseek import DeepSeekProvider


def _resolve_provider_class(provider_name: str):
    """Return the concrete BaseLLMProvider subclass for a provider identifier."""
    name = (provider_name or "ollama").lower().strip()
    if name == "gemini":
        from src.providers.gemini import GeminiFlashLiteProvider
        return GeminiFlashLiteProvider
    if name == "ollama":
        return LocalOllamaProvider
    if name in ("vllm", "lmstudio", "localai", "local-openai", "local"):
        from src.providers.llm import LocalOpenAIProvider
        return LocalOpenAIProvider
    if name == "nvidia":
        return NvidiaProvider
    if name == "groq":
        return GroqProvider
    if name == "deepseek":
        return DeepSeekProvider
    if name in ("openrouter", "openai"):
        return OpenRouterProvider
    if name in ("agy", "antigravity"):
        from src.providers.agy import AgyProvider
        return AgyProvider
    return LocalOllamaProvider


def get_provider_capabilities(provider_id: str) -> dict:
    """Derive provider capability flags directly from the provider class attributes."""
    cls = _resolve_provider_class(provider_id)
    unsupported = getattr(cls, "unsupported_params", frozenset()) or frozenset()
    return {
        "supports_temperature": "temperature" not in unsupported,
        "supports_max_tokens": "max_tokens" not in unsupported,
        "supports_streaming": True,
        "reports_usage": bool(getattr(cls, "reports_real_usage", False)),
    }


def instantiate_llm_provider(
    provider_name: str,
    api_key: str = "",
    model: str = "",
    base_url: str = "",
) -> BaseLLMProvider:
    """Instantiate a concrete BaseLLMProvider from already-resolved credentials."""
    name = (provider_name or "ollama").lower().strip()
    if name == "gemini":
        from src.providers.gemini import GeminiFlashLiteProvider
        return GeminiFlashLiteProvider(api_key=api_key or None, model=model or None)
    if name == "ollama":
        return LocalOllamaProvider(model=model or getattr(settings, "ollama_model", None), base_url=base_url or None)
    if name in ("vllm", "lmstudio", "localai", "local-openai", "local"):
        from src.providers.llm import LocalOpenAIProvider
        return LocalOpenAIProvider(api_key=api_key or "local", model=model or None, base_url=base_url or None)
    if name == "nvidia":
        return NvidiaProvider(api_key=api_key or None, model=model or None, base_url=base_url or None)
    if name == "groq":
        return GroqProvider(api_key=api_key or None, model=model or None)
    if name == "deepseek":
        return DeepSeekProvider(api_key=api_key or None, model=model or None, base_url=base_url or None)
    if name == "openrouter":
        return OpenRouterProvider(api_key=api_key or None, model=model or None, base_url=base_url or None)
    if name == "openai":
        return OpenRouterProvider(api_key=api_key or None, model=model or None, base_url=base_url or "https://api.openai.com/v1")
    if name in ("agy", "antigravity"):
        from src.providers.agy import AgyProvider
        return AgyProvider(model=model or None)
    return LocalOllamaProvider(model=model or getattr(settings, "ollama_model", None), base_url=base_url or None)


def get_llm_provider(
    provider_name: str = "",
    model: str = "",
    api_key: str = "",
    base_url: str = "",
) -> BaseLLMProvider:
    """Factory to instantiate the configured LLM provider, reading directly from SQLite user settings when not explicitly passed."""
    from src.core.provider_settings import resolve_provider_credentials_sync

    # If model is explicitly a deepseek model and provider is not specified
    if not provider_name and model:
        m_lower = model.lower()
        if "deepseek" in m_lower and "/" not in m_lower:
            creds = resolve_provider_credentials_sync("deepseek", explicit_key=api_key, explicit_model=model, explicit_base_url=base_url)
            return instantiate_llm_provider("deepseek", api_key=creds.get("api_key") or "", model=creds.get("model") or model, base_url=creds.get("base_url") or "")

    name = (provider_name or settings.default_llm_provider or "gemini").lower()
    if not provider_name and model:
        m_lower = model.lower()
        if "hydrogen" in m_lower or name in ("agy", "antigravity"):
            name = "agy"
        elif "gemini" in m_lower:
            name = "gemini"
        elif "deepseek" in m_lower and "/" not in m_lower:
            name = "deepseek"

    # Resolve from SQLite user settings (Settings UI) with fallback to env
    creds = resolve_provider_credentials_sync(name, explicit_key=api_key, explicit_model=model, explicit_base_url=base_url)
    return instantiate_llm_provider(
        name,
        api_key=creds.get("api_key") or "",
        model=creds.get("model") or model or "",
        base_url=creds.get("base_url") or base_url or "",
    )


async def get_llm_provider_async(
    provider_name: str = "",
    model: str = "",
    api_key: str = "",
    base_url: str = "",
) -> BaseLLMProvider:
    """Async non-blocking LLM provider factory using SQLAlchemy async session + 30s credential cache."""
    from src.core.provider_settings import resolve_provider_credentials_async

    if not provider_name and model:
        m_lower = model.lower()
        if "deepseek" in m_lower and "/" not in m_lower:
            creds = await resolve_provider_credentials_async("deepseek", explicit_key=api_key, explicit_model=model, explicit_base_url=base_url)
            return instantiate_llm_provider("deepseek", api_key=creds.get("api_key") or "", model=creds.get("model") or model, base_url=creds.get("base_url") or "")

    name = (provider_name or settings.default_llm_provider or "gemini").lower()
    if not provider_name and model:
        m_lower = model.lower()
        if "hydrogen" in m_lower or name in ("agy", "antigravity"):
            name = "agy"
        elif "gemini" in m_lower:
            name = "gemini"
        elif "deepseek" in m_lower and "/" not in m_lower:
            name = "deepseek"

    creds = await resolve_provider_credentials_async(name, explicit_key=api_key, explicit_model=model, explicit_base_url=base_url)
    return instantiate_llm_provider(
        name,
        api_key=creds.get("api_key") or "",
        model=creds.get("model") or model or "",
        base_url=creds.get("base_url") or base_url or "",
    )
