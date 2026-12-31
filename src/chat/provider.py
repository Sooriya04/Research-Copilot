"""
src/chat/provider.py
File use: Chat LLM provider ID resolution and async credential/instance resolution.
"""

from typing import Any, Callable, Optional, Tuple

from src.chat.errors import ChatError, ChatErrorCode
from src.core.config import settings
from src.providers.base import BaseLLMProvider
from src.providers.factory import instantiate_llm_provider


def resolve_chat_provider_id(provider: Optional[str], model: Optional[str]) -> str:
    """Resolve chat provider from explicit field, model name hint, or global default."""
    if provider and provider.strip():
        return provider.strip()
    m_lower = (model or "").lower()
    if "hydrogen" in m_lower:
        return "agy"
    if "gemini" in m_lower:
        return "gemini"
    return (settings.default_llm_provider or "gemini").strip()


async def resolve_chat_provider(
    provider_name: Optional[str],
    model_name: Optional[str],
    *,
    get_llm_provider_fn: Optional[Callable[..., Any]] = None,
    instantiate_llm_provider_fn: Optional[Callable[..., Any]] = None,
) -> Tuple[str, str, Any]:
    """Resolve credentials once asynchronously and instantiate the matching LLM provider."""
    from src.core.provider_settings import resolve_provider_credentials

    target_provider_id = resolve_chat_provider_id(provider_name, model_name)
    resolved_creds = await resolve_provider_credentials(
        provider_id=target_provider_id,
        explicit_model=model_name,
    )
    effective_provider_id = resolved_creds.get("provider_id") or target_provider_id
    active_model = resolved_creds.get("model") or model_name or ""

    if get_llm_provider_fn is not None:
        provider = get_llm_provider_fn(
            provider_name=effective_provider_id,
            model=resolved_creds.get("model"),
            api_key=resolved_creds.get("api_key"),
            base_url=resolved_creds.get("base_url"),
        )
    else:
        inst_fn = instantiate_llm_provider_fn or instantiate_llm_provider
        provider = inst_fn(
            effective_provider_id,
            api_key=resolved_creds.get("api_key") or "",
            model=resolved_creds.get("model") or model_name or "",
            base_url=resolved_creds.get("base_url") or "",
        )

    if resolved_creds.get("has_key") is False and isinstance(provider, BaseLLMProvider):
        raise ChatError(
            ChatErrorCode.bad_key,
            f"No API key configured for {effective_provider_id}",
            provider=effective_provider_id,
            retryable=False,
            http_status=401,
        )

    return effective_provider_id, active_model, provider
