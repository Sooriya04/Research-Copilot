import datetime
from fastapi import APIRouter

from src.core.config import settings
from src.providers.groq import GroqProvider
from src.providers.llm import LocalOllamaProvider
from src.core.provider_settings import resolve_provider_credentials

router = APIRouter(prefix="/api/v1/novelty", tags=["Novelty Studio"])


@router.get("/providers-status")
async def get_providers_status():
    """Returns live connection and configuration status for Gemini, Groq, and Ollama with SQLite DB persistence indicators."""
    gemini_creds = await resolve_provider_credentials("gemini")
    groq_creds = await resolve_provider_credentials("groq")
    ollama_creds = await resolve_provider_credentials("ollama")
    openrouter_creds = await resolve_provider_credentials("openrouter")
    nvidia_creds = await resolve_provider_credentials("nvidia")
    deepseek_creds = await resolve_provider_credentials("deepseek")
    agy_creds = await resolve_provider_credentials("agy")

    # Probe Groq dynamic models if key is present
    groq_models = ["qwen/qwen3.8-27b", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"]
    if groq_creds.get("has_key"):
        try:
            gp = GroqProvider(api_key=groq_creds["api_key"])
            live_models = await gp.list_models()
            if live_models:
                groq_models = live_models
        except Exception:
            pass

    # Probe Ollama locally
    ollama_url = ollama_creds.get("base_url") or settings.ollama_base_url
    ollama_provider = LocalOllamaProvider(base_url=ollama_url)
    ollama_check = await ollama_provider.test_connection()
    ollama_models = ollama_check.get("models", []) if ollama_check.get("success") else []
    phi_match = next((m for m in ollama_models if "phi4" in m.lower()), None)
    default_ollama = ollama_creds.get("model") or phi_match or (ollama_models[0] if ollama_models else "phi4-mini")

    return {
        "providers": {
            "gemini": {
                "name": "Google Gemini",
                "configured": gemini_creds["has_key"],
                "has_key": gemini_creds["has_key"],
                "stored_in_db": gemini_creds["stored_in_db"],
                "key_source": gemini_creds["key_source"],
                "api_key_masked": gemini_creds["api_key_masked"],
                "default_model": gemini_creds.get("model") or "gemini-2.5-flash",
                "supported_models": [
                    "gemini-2.5-flash",
                    "gemini-2.5-pro",
                    "gemini-1.5-flash",
                    "gemini-1.5-pro",
                ],
                "badge": "Cloud Fast",
            },
            "groq": {
                "name": "Groq LPU",
                "configured": groq_creds["has_key"],
                "has_key": groq_creds["has_key"],
                "stored_in_db": groq_creds["stored_in_db"],
                "key_source": groq_creds["key_source"],
                "api_key_masked": groq_creds["api_key_masked"],
                "default_model": groq_creds.get("model") or (groq_models[0] if groq_models else "qwen/qwen3.8-27b"),
                "supported_models": groq_models,
                "badge": "Ultra Speed",
            },
            "ollama": {
                "name": "Local Ollama",
                "configured": ollama_check.get("success", False),
                "online": ollama_check.get("success", False),
                "stored_in_db": ollama_creds["stored_in_db"],
                "base_url": ollama_url,
                "default_model": default_ollama,
                "supported_models": ollama_models if ollama_models else ["phi4-mini", "llama3", "mistral", "qwen2.5"],
                "latency_ms": ollama_check.get("latency_ms"),
                "badge": "Local & Private",
            },
            "openrouter": {
                "name": "OpenRouter",
                "configured": openrouter_creds["has_key"],
                "has_key": openrouter_creds["has_key"],
                "stored_in_db": openrouter_creds["stored_in_db"],
                "key_source": openrouter_creds["key_source"],
                "api_key_masked": openrouter_creds["api_key_masked"],
                "default_model": openrouter_creds.get("model") or "anthropic/claude-3.5-sonnet",
                "supported_models": [
                    "anthropic/claude-3.5-sonnet",
                    "deepseek/deepseek-r1",
                    "meta-llama/llama-3.3-70b-instruct",
                    "google/gemini-2.0-flash-001",
                    "openai/gpt-4o-mini",
                ],
                "badge": "Universal Frontier",
            },
            "nvidia": {
                "name": "NVIDIA NIM",
                "configured": nvidia_creds["has_key"],
                "has_key": nvidia_creds["has_key"],
                "stored_in_db": nvidia_creds["stored_in_db"],
                "key_source": nvidia_creds["key_source"],
                "api_key_masked": nvidia_creds["api_key_masked"],
                "default_model": nvidia_creds.get("model") or "meta/llama-3.3-70b-instruct",
                "supported_models": [
                    "meta/llama-3.3-70b-instruct",
                    "nvidia/llama-3.1-nemotron-70b-instruct",
                    "deepseek-ai/deepseek-r1",
                    "mistralai/mixtral-8x22b-instruct-v0.1",
                    "meta/llama-3.1-405b-instruct",
                    "meta/llama-3.1-8b-instruct",
                ],
                "badge": "Enterprise NIM",
            },
            "deepseek": {
                "name": "DeepSeek AI",
                "configured": deepseek_creds["has_key"],
                "has_key": deepseek_creds["has_key"],
                "stored_in_db": deepseek_creds["stored_in_db"],
                "key_source": deepseek_creds["key_source"],
                "api_key_masked": deepseek_creds["api_key_masked"],
                "default_model": deepseek_creds.get("model") or "deepseek-chat",
                "supported_models": [
                    "deepseek-chat",
                    "deepseek-reasoner",
                ],
                "badge": "Reasoning & Coding",
            },
            "agy": {
                "name": "Antigravity (agy)",
                "configured": agy_creds["has_key"],
                "has_key": agy_creds["has_key"],
                "stored_in_db": agy_creds["stored_in_db"],
                "key_source": agy_creds["key_source"],
                "api_key_masked": agy_creds["api_key_masked"],
                "default_model": agy_creds.get("model") or "gemini-4-hydrogen-medium",
                "supported_models": [
                    "gemini-4-hydrogen-medium",
                    "gemini-4-hydrogen-high",
                    "gemini-4-hydrogen-xhigh",
                    "gemini-4-hydrogen-low",
                ],
                "badge": "Local CLI Agent",
            },
        },
        "system_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
