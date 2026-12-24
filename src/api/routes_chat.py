"""
src/api/routes_chat.py
File use: FastAPI router for Research Chat (/api/v1/chat/*): synchronous RAG/LLM messaging, SSE streaming, regenerate/edit/feedback, and SQLite thread/message CRUD.
- _resolve_chat_provider_id / _resolve_chat_provider: Resolves provider credentials once asynchronously per request.
- _derive_thread_title / _validate_and_persist_user_message / _persist_assistant_message: Persist chat turns and auto-title new threads.
- stream_chat_turn: Shared SSE async generator for /stream, /regenerate, and /messages/{id} edit (supports Paper RAG, plain streaming, partial save, and error events).
- chat_message_endpoint (POST /api/v1/chat/message): Runs PaperRAGService or LLM completion, returning structured ChatError JSON on failure.
- chat_stream_endpoint (POST /api/v1/chat/stream): Streams SSE turns via stream_chat_turn.
- regenerate_chat_thread (POST /api/v1/chat/threads/{thread_id}/regenerate): Re-runs last user turn via SSE with deferred old-assistant deletion and busy lock.
- edit_chat_message (PUT /api/v1/chat/messages/{message_id}): Atomically updates a user message, truncates later turns, updates auto-title if applicable, and streams via SSE.
- submit_message_feedback (POST /api/v1/chat/messages/{message_id}/feedback): Stores thumbs up/down/clear and optional comment on assistant messages.
- list_chat_threads / create_chat_thread / import_chat_threads / rename_chat_thread / delete_chat_thread / list_chat_thread_messages: Manage persistent threads and paginated messages.
"""

import asyncio
import json
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import EventSourceResponse
from src.chat.budget import count_tokens, fit_messages, get_context_window
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.chat.history import select_history
from src.chat.limits import MAX_THREAD_SYSTEM_PROMPT_CHARS, validate_chat_request_limits
from src.chat.suggestions import generate_suggestions, should_skip_suggestions
from src.core.config import settings
from src.core.database import get_db
from src.core.logger import logger
from src.core.models import ChatMessageModel, ChatThreadModel, WorkspaceModel, utcnow
from src.providers.base import BaseLLMProvider, ChatMessage, Usage
from src.providers.factory import get_llm_provider, instantiate_llm_provider
from src.rag.context_builder import append_custom_instructions
from src.rag.service import PaperRAGService

_DEFAULT_GET_LLM_PROVIDER = get_llm_provider

router = APIRouter(prefix="/api/v1/chat", tags=["Workbench Chat & Streaming"])
rag_service = PaperRAGService()
_ACTIVE_THREAD_GENERATIONS: set[str] = set()


def _resolve_chat_provider_id(provider: Optional[str], model: Optional[str]) -> str:
    """Resolve chat provider from explicit field, model name hint, or global default."""
    if provider and provider.strip():
        return provider.strip()
    m_lower = (model or "").lower()
    if "hydrogen" in m_lower:
        return "agy"
    if "gemini" in m_lower:
        return "gemini"
    return (settings.default_llm_provider or "gemini").strip()


async def _resolve_chat_provider(provider_name: Optional[str], model_name: Optional[str]):
    """Resolve credentials once asynchronously and instantiate the matching LLM provider."""
    from src.core.provider_settings import resolve_provider_credentials

    target_provider_id = _resolve_chat_provider_id(provider_name, model_name)
    resolved_creds = await resolve_provider_credentials(
        provider_id=target_provider_id,
        explicit_model=model_name,
    )
    effective_provider_id = resolved_creds.get("provider_id") or target_provider_id
    active_model = resolved_creds.get("model") or model_name or ""

    if get_llm_provider is not _DEFAULT_GET_LLM_PROVIDER:
        provider = get_llm_provider(
            provider_name=effective_provider_id,
            model=resolved_creds.get("model"),
            api_key=resolved_creds.get("api_key"),
            base_url=resolved_creds.get("base_url"),
        )
    else:
        provider = instantiate_llm_provider(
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


MAX_CHAT_PAPER_IDS = 5


def _resolve_paper_ids(
    paper_id: Optional[str],
    paper_ids: Optional[List[str]],
) -> tuple[List[str], Optional[ChatError]]:
    """Resolve and deduplicate paper_ids (else [paper_id]), enforcing MAX_CHAT_PAPER_IDS=5."""
    raw = list(paper_ids) if (paper_ids is not None and len(paper_ids) > 0) else ([paper_id] if paper_id else [])
    deduped: List[str] = []
    seen: set[str] = set()
    for p in raw:
        clean = (p or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            deduped.append(clean)
    if len(deduped) > MAX_CHAT_PAPER_IDS:
        return [], ChatError(
            ChatErrorCode.invalid_request,
            "You can select up to 5 papers",
            retryable=False,
            http_status=400,
        )
    return deduped, None


def _paper_ids_from_citations(citations: Optional[List[Dict[str, Any]]]) -> List[str]:
    """Extract unique paper_ids ordered by paper_index from stored citations_json."""
    if not citations:
        return []
    ordered = sorted(
        (c for c in citations if isinstance(c, dict) and c.get("paper_id")),
        key=lambda c: int(c.get("paper_index") or 1),
    )
    out: List[str] = []
    seen: set[str] = set()
    for c in ordered:
        pid = str(c["paper_id"]).strip()
        if pid and pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out[:MAX_CHAT_PAPER_IDS]


class ResearchChatRequest(BaseModel):
    messages: List[ChatMessage]
    thread_id: Optional[str] = None
    paper_id: Optional[str] = None
    paper_title: Optional[str] = None
    paper_abstract: Optional[str] = None
    paper_markdown: Optional[str] = None
    workspace_topic: Optional[str] = None
    workspace_id: Optional[str] = None
    workspace_memories: Optional[List[Dict[str, Any]]] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = "auto"  # "auto" | "paper" | "research"
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class ChatStreamRequest(BaseModel):
    messages: List[ChatMessage]
    thread_id: Optional[str] = None
    model: Optional[str] = None
    provider: Optional[str] = None
    paper_id: Optional[str] = None
    paper_ids: Optional[List[str]] = None
    paper_referenced: Optional[str] = None
    citations: Optional[List[Dict[str, Any]]] = None
    web_sources: Optional[List[Dict[str, Any]]] = None
    mode: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


def _build_usage_dict(
    prompt_tokens: Optional[int],
    completion_tokens: Optional[int],
    latency_ms: Optional[int],
    first_token_ms: Optional[int],
    estimated: bool,
) -> Dict[str, Any]:
    total = (
        prompt_tokens + completion_tokens
        if (prompt_tokens is not None and completion_tokens is not None)
        else None
    )
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total,
        "latency_ms": latency_ms,
        "first_token_ms": first_token_ms,
        "estimated": bool(estimated),
    }


def _finalize_usage(
    prompt_messages: List[ChatMessage],
    reply_text: str,
    reported_usage: Optional[Usage],
    *,
    latency_ms: int,
    first_token_ms: Optional[int] = None,
    force_estimated: bool = False,
) -> Dict[str, Any]:
    if (
        not force_estimated
        and reported_usage is not None
        and (reported_usage.prompt_tokens is not None or reported_usage.completion_tokens is not None)
    ):
        pt = reported_usage.prompt_tokens
        ct = reported_usage.completion_tokens
        if pt is None:
            pt = sum(count_tokens(m.content or "") for m in prompt_messages)
        if ct is None:
            ct = count_tokens(reply_text or "")
        return _build_usage_dict(pt, ct, latency_ms, first_token_ms, False)

    pt = sum(count_tokens(m.content or "") for m in prompt_messages)
    ct = count_tokens(reply_text or "")
    return _build_usage_dict(pt, ct, latency_ms, first_token_ms, True)


def _prepare_generation_params(
    provider: Any,
    temperature: Optional[float],
    max_tokens: Optional[int],
    window: int,
    prompt_tokens_est: int,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """Clamp max_tokens to available window and record provider-ignored params."""
    max_allowed = max(16, window - prompt_tokens_est - 256)
    effective_max_tokens = max_tokens
    max_tokens_clamped = False
    if max_tokens is not None and max_tokens > max_allowed:
        effective_max_tokens = max_allowed
        max_tokens_clamped = True

    unsupported = set(getattr(provider, "unsupported_params", ()) or ())
    params_ignored: List[str] = []
    call_kwargs: Dict[str, Any] = {}
    if temperature is not None:
        if "temperature" in unsupported:
            params_ignored.append("temperature")
        else:
            call_kwargs["temperature"] = float(temperature)
    if effective_max_tokens is not None:
        if "max_tokens" in unsupported:
            params_ignored.append("max_tokens")
        else:
            call_kwargs["max_tokens"] = int(effective_max_tokens)

    params_meta: Dict[str, Any] = {
        "temperature": temperature,
        "max_tokens": effective_max_tokens,
        "params_ignored": params_ignored,
    }
    if max_tokens_clamped:
        params_meta["max_tokens_clamped"] = True
    return call_kwargs, params_meta


def _format_trimming_message(report: Dict[str, Any]) -> str:
    h_drop = int(report.get("history_dropped") or 0)
    s_drop = int(report.get("sources_dropped") or 0)
    parts: List[str] = []
    if h_drop > 0:
        parts.append(f"{h_drop} older {'message' if h_drop == 1 else 'messages'}")
    if s_drop > 0:
        parts.append(f"{s_drop} {'source' if s_drop == 1 else 'sources'}")
    return f"Trimmed {' and '.join(parts)} to fit the model's context"


async def _load_thread_custom_instructions(
    db: AsyncSession,
    thread_id: Optional[str],
) -> Optional[str]:
    if not thread_id:
        return None
    thread = await db.get(ChatThreadModel, thread_id)
    if thread is None:
        return None
    cleaned = (thread.system_prompt or "").strip()
    return cleaned or None


async def _load_thread_workspace_id(
    db: AsyncSession,
    thread_id: Optional[str],
) -> Optional[str]:
    if not thread_id:
        return None
    thread = await db.get(ChatThreadModel, thread_id)
    return thread.workspace_id if thread is not None else None


class ResearchChatResponse(BaseModel):
    response: str
    paper_referenced: Optional[str] = None
    citations: Optional[List[Dict[str, Any]]] = None
    web_sources: Optional[List[Dict[str, Any]]] = None
    external_search_used: bool = False
    mode: str = "auto"
    status: str = "success"
    provider: Optional[str] = None
    model: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None


SYSTEM_RESEARCH_PROMPT = """You are Research Copilot AI, an autonomous AI research engineer and scientific reasoning assistant.
Your goal is to assist researchers throughout the research lifecycle: exploring literature, dissecting architectures, identifying research gaps, verifying mathematical formulas, and planning reproducible experiments.

Guidelines:
1. Prioritize factual correctness, mathematical precision, and grounded citations.
2. Use GitHub Flavored Markdown, bullet points, and KaTeX mathematical notation (e.g. $W_q, W_k, W_v$ or $$\\mathcal{L}_{total}$$).
3. Ground your explanations directly in the paper context and workspace research memory provided below.
4. Highlight empirical baselines, limitations, and reproducible implementation details.
5. Strictly respect recorded workspace constraints, architectural decisions, and active hypotheses."""


DEFAULT_THREAD_TITLES = {"", "new chat", "new conversation"}


def _derive_thread_title(content: str, max_len: int = 60) -> str:
    collapsed = " ".join((content or "").split())
    if not collapsed:
        return "New Chat"
    if len(collapsed) <= max_len:
        return collapsed
    cutoff = max_len - 3
    trimmed = collapsed[:cutoff]
    if " " in trimmed:
        word_bound = trimmed.rsplit(" ", 1)[0]
        if len(word_bound) >= cutoff // 2:
            trimmed = word_bound
    return f"{trimmed.rstrip()}..."


async def _validate_and_persist_user_message(
    db: AsyncSession,
    thread_id: Optional[str],
    messages: List[ChatMessage],
    *,
    paper_referenced: Optional[str] = None,
    mode: Optional[str] = None,
) -> Optional[str]:
    """Validate thread exists and persist the latest user message before generation."""
    norm_tid = _normalize_optional_str(thread_id)
    if norm_tid is None:
        return None

    thread = await db.get(ChatThreadModel, norm_tid)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat thread '{norm_tid}' not found.",
        )

    user_msgs = [m for m in messages if m.role == "user"]
    if not user_msgs:
        return norm_tid

    latest_user = user_msgs[-1]
    try:
        current_title = (thread.title or "").strip().lower()
        if current_title in DEFAULT_THREAD_TITLES:
            prior_user_count = (
                await db.execute(
                    select(func.count(ChatMessageModel.id)).where(
                        ChatMessageModel.thread_id == norm_tid,
                        ChatMessageModel.role == "user",
                    )
                )
            ).scalar() or 0
            if prior_user_count == 0:
                thread.title = _derive_thread_title(latest_user.content)

        now = utcnow()
        db.add(
            ChatMessageModel(
                thread_id=norm_tid,
                role="user",
                content=latest_user.content,
                paper_referenced=_normalize_optional_str(paper_referenced),
                citations_json=[],
                web_sources_json=[],
                mode=_normalize_optional_str(mode),
                created_at=now,
            )
        )
        thread.updated_at = now
        await db.commit()
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.error("[ChatPersist] Failed to save user message for thread %s: %s", norm_tid, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to persist user chat message.",
        ) from exc

    return norm_tid


async def _persist_assistant_message(
    db: AsyncSession,
    thread_id: str,
    *,
    content: str,
    paper_referenced: Optional[str] = None,
    citations: Optional[List[Dict[str, Any]]] = None,
    web_sources: Optional[List[Dict[str, Any]]] = None,
    mode: Optional[str] = None,
    is_partial: bool = False,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Persist an assistant message, bump thread.updated_at, and return the saved message ID."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        logger.warning("[ChatPersist] Thread %s disappeared before assistant message save.", thread_id)
        return None

    norm_mode = _normalize_optional_str(mode)
    effective_mode = (f"{norm_mode}:partial" if norm_mode else "partial") if is_partial else norm_mode
    now = utcnow()
    usage_dict = usage or {}
    msg_row = ChatMessageModel(
        thread_id=thread_id,
        role="assistant",
        content=content,
        paper_referenced=_normalize_optional_str(paper_referenced),
        citations_json=list(citations or []),
        web_sources_json=list(web_sources or []),
        mode=effective_mode,
        provider=_normalize_optional_str(provider),
        model=_normalize_optional_str(model),
        prompt_tokens=usage_dict.get("prompt_tokens"),
        completion_tokens=usage_dict.get("completion_tokens"),
        latency_ms=usage_dict.get("latency_ms"),
        first_token_ms=usage_dict.get("first_token_ms"),
        usage_estimated=usage_dict.get("estimated") if usage is not None else None,
        created_at=now,
    )
    db.add(msg_row)
    thread.updated_at = now
    await db.commit()
    await db.refresh(msg_row)
    return msg_row.id


async def _persist_assistant_message_new_session(
    session_factory: Optional[async_sessionmaker],
    thread_id: str,
    **kwargs: Any,
) -> Optional[int]:
    """Persist assistant message using an independent session (safe after streaming response returns)."""
    if session_factory is None:
        return None
    try:
        async with session_factory() as session:
            return await _persist_assistant_message(session, thread_id, **kwargs)
    except SQLAlchemyError as exc:
        logger.error("[ChatPersist] Failed to save streamed assistant message for thread %s: %s", thread_id, exc)
        return None


@router.post("/message", response_model=ResearchChatResponse)
async def chat_message_endpoint(req: ResearchChatRequest, db: AsyncSession = Depends(get_db)):
    """Context-aware conversational research Q&A assistant with long-term workspace memory & Paper RAG."""
    limit_err = validate_chat_request_limits(
        req.messages,
        workspace_memories=req.workspace_memories,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
    )
    if limit_err is not None:
        return JSONResponse(status_code=limit_err.http_status, content={"error": limit_err.to_dict()})

    persisted_thread_id = await _validate_and_persist_user_message(
        db,
        req.thread_id,
        req.messages,
        paper_referenced=req.paper_title,
        mode=req.mode,
    )
    custom_instructions = await _load_thread_custom_instructions(db, persisted_thread_id)
    thread_workspace_id = await _load_thread_workspace_id(db, persisted_thread_id)

    response_obj: Optional[ResearchChatResponse] = None
    target_provider_id = _resolve_chat_provider_id(req.provider, req.model)
    req_start = time.monotonic()

    # 1. If paper_id is provided, prioritize Hybrid Paper RAG retrieval
    if req.paper_id and req.messages:
        user_msgs = [m for m in req.messages if m.role == "user"]
        if user_msgs:
            latest_query = user_msgs[-1].content
            rag_history = select_history(req.messages)
            try:
                rag_res = await rag_service.answer_question(
                    paper_id=req.paper_id,
                    question=latest_query,
                    db=db,
                    llm_model=req.model,
                    mode=req.mode or "auto",
                    provider_name=target_provider_id,
                    history=rag_history,
                    custom_instructions=custom_instructions,
                    temperature=req.temperature,
                    max_tokens=req.max_tokens,
                    workspace_id=req.workspace_id,
                )
                if rag_res.status == "paper_not_found":
                    pnf_err = ChatError(
                        ChatErrorCode.paper_not_found,
                        "This paper isn't in your library or workspace anymore. Add it again or pick another paper.",
                        provider=target_provider_id,
                        retryable=False,
                        http_status=404,
                    )
                    return JSONResponse(status_code=pnf_err.http_status, content={"error": pnf_err.to_dict()})
                if rag_res.status == "success":
                    response_obj = ResearchChatResponse(
                        response=rag_res.answer,
                        paper_referenced=rag_res.paper_title or req.paper_title,
                        citations=[c.dict() if hasattr(c, "dict") else dict(c) for c in rag_res.citations],
                        web_sources=[w.dict() if hasattr(w, "dict") else dict(w) for w in rag_res.web_sources],
                        external_search_used=rag_res.external_search_used,
                        mode=rag_res.mode,
                        status="success",
                        provider=getattr(rag_res, "provider", None) or target_provider_id,
                        model=getattr(rag_res, "model", None) or req.model,
                        usage=getattr(rag_res, "usage", None),
                    )
                elif rag_res.status == "no_relevant_information":
                    clean_mode = (req.mode or "auto").strip().lower()
                    has_web = bool(rag_res.web_sources or rag_res.external_search_used)
                    if clean_mode in ("paper", "paper_only") or not has_web:
                        response_obj = ResearchChatResponse(
                            response="I couldn't find enough information about this in the paper.",
                            paper_referenced=rag_res.paper_title or req.paper_title,
                            citations=[],
                            web_sources=[],
                            external_search_used=False,
                            mode=req.mode or "auto",
                            status="no_relevant_information",
                            provider=getattr(rag_res, "provider", None) or target_provider_id,
                            model=getattr(rag_res, "model", None) or req.model,
                            usage=getattr(rag_res, "usage", None)
                            or _build_usage_dict(
                                0, 0, int((time.monotonic() - req_start) * 1000), None, False
                            ),
                        )
            except ChatError as ce:
                if ce.code == ChatErrorCode.context_too_large:
                    return JSONResponse(status_code=ce.http_status, content={"error": ce.to_dict()})
                logger.warning("[ChatEndpoint] RAG pipeline fallback: %s", ce)
            except Exception as ex:
                logger.warning("[ChatEndpoint] RAG pipeline fallback: %s", ex)

    # 2. Standard Workspace / Augmented Prompt Synthesis
    if response_obj is None:
        try:
            effective_provider_id, _, provider = await _resolve_chat_provider(
                target_provider_id, req.model
            )
        except Exception as exc:
            chat_err = classify_provider_exception(exc, target_provider_id)
            return JSONResponse(status_code=chat_err.http_status, content={"error": chat_err.to_dict()})

        augmented_messages: List[ChatMessage] = []

        # Build Grounding System Prompt
        context_parts = [SYSTEM_RESEARCH_PROMPT]
        if req.workspace_topic:
            context_parts.append(f"\nActive Research Workspace Topic: '{req.workspace_topic}'")
        if req.workspace_memories:
            mem_lines = ["\nActive Workspace Research Memory (Decisions, Constraints & Hypotheses):"]
            for mem in req.workspace_memories:
                cat = str(mem.get("category", "note")).upper()
                title = mem.get("title", "")
                content = mem.get("content", "")
                mem_status = str(mem.get("status", "active")).upper()
                mem_lines.append(f"- [{cat} | {mem_status}] **{title}**: {content}")
            context_parts.append("\n".join(mem_lines))
        if req.paper_title:
            context_parts.append(f"\nActive Paper Under Investigation: '{req.paper_title}'")
        if req.paper_abstract:
            context_parts.append(f"\nAbstract:\n{req.paper_abstract[:1200]}")
        if req.paper_markdown:
            context_parts.append(f"\nRelevant Paper Sections:\n{req.paper_markdown[:4000]}")

        augmented_messages.append(
            ChatMessage(
                role="system",
                content=append_custom_instructions("\n".join(context_parts), custom_instructions),
            )
        )

        for m in req.messages:
            if (m.role or "").lower() != "system":
                augmented_messages.append(m)

        target_model = req.model or getattr(provider, "model", None) or getattr(provider, "default_model", None)
        window = get_context_window(effective_provider_id, target_model)
        reserve_output = min(req.max_tokens, max(16, window // 2)) if req.max_tokens is not None else min(2048, window // 4)
        try:
            fitted_messages, budget_report = fit_messages(augmented_messages, window, reserve_output)
        except ChatError as ce:
            return JSONResponse(status_code=ce.http_status, content={"error": ce.to_dict()})

        call_kwargs, _ = _prepare_generation_params(
            provider,
            req.temperature,
            req.max_tokens,
            window,
            budget_report["prompt_tokens_est"],
        )
        try:
            reported_usage = None
            if hasattr(provider, "complete_ex") and callable(getattr(provider, "complete_ex")):
                reply, reported_usage = await provider.complete_ex(fitted_messages, model=target_model, json_mode=False, **call_kwargs)
            else:
                reply = await provider.complete(fitted_messages, model=target_model, json_mode=False, **call_kwargs)
            # Clean JSON wrappers if LLM returned JSON formatted text
            if reply.strip().startswith("{"):
                try:
                    data = json.loads(reply)
                    if isinstance(data, dict):
                        reply = data.get("response") or data.get("summary") or data.get("message") or reply
                except Exception:
                    pass
            latency_ms = int((time.monotonic() - req_start) * 1000)
            usage_dict = _finalize_usage(
                fitted_messages,
                reply,
                reported_usage,
                latency_ms=latency_ms,
                first_token_ms=None,
            )
            response_obj = ResearchChatResponse(
                response=reply,
                paper_referenced=req.paper_title,
                mode=req.mode or "auto",
                status="success",
                provider=effective_provider_id,
                model=target_model,
                usage=usage_dict,
            )
        except Exception as e:
            chat_err = classify_provider_exception(e, effective_provider_id)
            logger.warning("[ChatEndpoint] Provider error (%s): %s", chat_err.code.value, chat_err.message)
            return JSONResponse(status_code=chat_err.http_status, content={"error": chat_err.to_dict()})

    if persisted_thread_id is not None and response_obj.status == "success":
        try:
            await _persist_assistant_message(
                db,
                persisted_thread_id,
                content=response_obj.response,
                paper_referenced=response_obj.paper_referenced,
                citations=response_obj.citations,
                web_sources=response_obj.web_sources,
                mode=response_obj.mode,
                is_partial=False,
                provider=response_obj.provider,
                model=response_obj.model,
                usage=response_obj.usage,
            )
        except SQLAlchemyError as exc:
            await db.rollback()
            logger.error("[ChatPersist] Failed to save assistant message for thread %s: %s", persisted_thread_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist assistant chat message.",
            ) from exc

    return response_obj


async def stream_chat_turn(
    *,
    messages: List[ChatMessage],
    db: AsyncSession,
    stream_session_factory: Optional[async_sessionmaker],
    persisted_thread_id: Optional[str],
    provider: Any,
    resolved_provider_id: str,
    active_model: str,
    preflight_error: Optional[ChatError] = None,
    target_paper_id: Optional[str] = None,
    target_paper_ids: Optional[List[str]] = None,
    paper_referenced: Optional[str] = None,
    citations: Optional[List[Dict[str, Any]]] = None,
    web_sources: Optional[List[Dict[str, Any]]] = None,
    mode: Optional[str] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
    custom_instructions: Optional[str] = None,
    workspace_id: Optional[str] = None,
    on_before_save: Optional[Callable[[], Awaitable[None]]] = None,
    busy_thread_id: Optional[str] = None,
):
    """Shared SSE generator for /chat/stream, /regenerate, and /messages/{id} edit."""
    req_start = time.monotonic()
    first_token_ms: Optional[int] = None
    before_save_ran = False

    async def _run_before_save_once() -> None:
        nonlocal before_save_ran
        if not before_save_ran and on_before_save is not None:
            before_save_ran = True
            await on_before_save()

    try:
        if preflight_error is not None:
            yield {
                "event": "error",
                "data": json.dumps(preflight_error.to_dict()),
            }
            yield {
                "event": "done",
                "data": json.dumps({"status": "error"}),
            }
            return

        chunks: List[str] = []
        persisted = False
        stream_messages = messages
        effective_citations = citations
        effective_web_sources = web_sources
        effective_paper_ref = paper_referenced
        effective_mode = mode

        resolved_ids = list(target_paper_ids) if target_paper_ids else ([target_paper_id] if target_paper_id else [])
        if resolved_ids:
            user_msgs = [m for m in messages if m.role == "user"]
            latest_query = user_msgs[-1].content if user_msgs else ""
            rag_history = select_history(messages)
            status_queue: asyncio.Queue = asyncio.Queue()

            async def _on_status(stage: str, msg_text: str) -> None:
                await status_queue.put({"stage": stage, "message": msg_text})

            async def _run_prepare():
                return await rag_service.prepare(
                    question=latest_query,
                    paper_id=resolved_ids[0],
                    paper_ids=resolved_ids,
                    db=db,
                    mode=mode or "auto",
                    on_status=_on_status,
                    history=rag_history,
                    provider_name=resolved_provider_id,
                    custom_instructions=custom_instructions,
                    workspace_id=workspace_id,
                )

            prep_task = asyncio.create_task(_run_prepare())
            while not prep_task.done():
                try:
                    st = await asyncio.wait_for(status_queue.get(), timeout=0.05)
                    yield {"event": "status", "data": json.dumps(st)}
                except asyncio.TimeoutError:
                    continue
            while not status_queue.empty():
                st = status_queue.get_nowait()
                yield {"event": "status", "data": json.dumps(st)}

            try:
                prepared = prep_task.result()
            except Exception as prep_exc:
                logger.error("[ChatStream] prepare() failed for paper '%s': %s", target_paper_id, prep_exc)
                err_obj = ChatError(
                    ChatErrorCode.provider_error,
                    "Couldn't read the paper context",
                    provider=resolved_provider_id,
                    retryable=True,
                    http_status=500,
                )
                yield {"event": "error", "data": json.dumps(err_obj.to_dict())}
                yield {"event": "done", "data": json.dumps({"status": "error"})}
                return

            if prepared.status == "paper_not_found":
                err_obj = ChatError(
                    ChatErrorCode.paper_not_found,
                    "This paper isn't in your library or workspace anymore. Add it again or pick another paper.",
                    provider=resolved_provider_id,
                    retryable=False,
                    http_status=404,
                )
                yield {"event": "error", "data": json.dumps(err_obj.to_dict())}
                yield {"event": "done", "data": json.dumps({"status": "error"})}
                return

            effective_citations = [
                c.model_dump() if hasattr(c, "model_dump") else (c.dict() if hasattr(c, "dict") else dict(c))
                for c in prepared.citations
            ]
            effective_web_sources = [
                w.model_dump() if hasattr(w, "model_dump") else (w.dict() if hasattr(w, "dict") else dict(w))
                for w in prepared.web_sources
            ]
            effective_paper_ref = prepared.paper_title or paper_referenced
            effective_mode = prepared.mode_used

            sources_meta = {
                "paper_ids": getattr(prepared, "paper_ids", resolved_ids),
                "papers": getattr(prepared, "papers", []),
                "skipped_papers": getattr(prepared, "skipped_papers", []),
                "paper_states": getattr(prepared, "paper_states", []),
            }
            prep_ret_mode = getattr(prepared, "retrieval_mode", None)
            if prep_ret_mode is not None:
                sources_meta["retrieval_mode"] = prep_ret_mode
                sources_meta["lexical_reason"] = getattr(prepared, "lexical_reason", None)

            if prepared.status == "no_relevant_information":
                yield {
                    "event": "sources",
                    "data": json.dumps({
                        "citations": [],
                        "web_sources": [],
                        "mode_used": prepared.mode_used,
                        "router_reason": prepared.router_reason,
                        **sources_meta,
                    }),
                }
                guard_text = (
                    "I couldn't find enough information about this in the selected papers."
                    if len(getattr(prepared, "paper_ids", resolved_ids)) > 1
                    else "I couldn't find enough information about this in the paper."
                )
                await _run_before_save_once()
                yield {"event": "delta", "data": json.dumps({"content": guard_text})}
                guard_latency = int((time.monotonic() - req_start) * 1000)
                guard_usage = _build_usage_dict(0, 0, guard_latency, None, False)
                saved_id = None
                if persisted_thread_id is not None:
                    saved_id = await _persist_assistant_message_new_session(
                        stream_session_factory,
                        persisted_thread_id,
                        content=guard_text,
                        paper_referenced=effective_paper_ref,
                        citations=[],
                        web_sources=[],
                        mode=effective_mode,
                        is_partial=False,
                        provider=resolved_provider_id,
                        model=active_model,
                        usage=guard_usage,
                    )
                yield {
                    "event": "done",
                    "data": json.dumps({
                        "status": "completed",
                        "message_id": saved_id,
                        "model": active_model,
                        "provider": resolved_provider_id,
                        "usage": guard_usage,
                    }),
                }
                return

            stream_messages = prepared.messages
        elif custom_instructions:
            has_sys = any((m.role or "").lower() == "system" for m in stream_messages)
            if has_sys:
                stream_messages = [
                    ChatMessage(
                        role="system",
                        content=append_custom_instructions(m.content or "", custom_instructions),
                    )
                    if (m.role or "").lower() == "system"
                    else m
                    for m in stream_messages
                ]
            else:
                stream_messages = [
                    ChatMessage(
                        role="system",
                        content=append_custom_instructions(SYSTEM_RESEARCH_PROMPT, custom_instructions),
                    ),
                    *stream_messages,
                ]

        window = get_context_window(resolved_provider_id, active_model)
        reserve_output = min(max_tokens, max(16, window // 2)) if max_tokens is not None else min(2048, window // 4)
        try:
            stream_messages, budget_report = fit_messages(stream_messages, window, reserve_output)
        except ChatError as ce:
            yield {"event": "error", "data": json.dumps(ce.to_dict())}
            yield {"event": "done", "data": json.dumps({"status": "error"})}
            return

        if resolved_ids:
            if budget_report["sources_dropped"] > 0 and effective_citations:
                final_txt = stream_messages[-1].content if stream_messages else ""
                effective_citations = [
                    c for c in effective_citations
                    if c.get("chunk_id") and str(c.get("chunk_id")) in final_txt
                ]
            yield {
                "event": "sources",
                "data": json.dumps({
                    "citations": effective_citations,
                    "web_sources": effective_web_sources,
                    "mode_used": prepared.mode_used,
                    "router_reason": prepared.router_reason,
                    **sources_meta,
                }),
            }

        if budget_report["history_dropped"] > 0 or budget_report["sources_dropped"] > 0:
            yield {
                "event": "status",
                "data": json.dumps({
                    "stage": "trimming",
                    "message": _format_trimming_message(budget_report),
                }),
            }

        if resolved_ids:
            yield {
                "event": "status",
                "data": json.dumps({"stage": "generating", "message": "Generating answer..."}),
            }

        call_kwargs, params_meta = _prepare_generation_params(
            provider,
            temperature,
            max_tokens,
            window,
            budget_report["prompt_tokens_est"],
        )

        reported_usage: Optional[Usage] = None
        try:
            use_ex = hasattr(provider, "stream_chat_ex") and callable(getattr(provider, "stream_chat_ex"))
            stream_iter = (
                provider.stream_chat_ex(stream_messages, model=active_model, **call_kwargs)
                if use_ex
                else provider.stream_chat(stream_messages, model=active_model, **call_kwargs)
            )
            async for item in stream_iter:
                if isinstance(item, Usage):
                    reported_usage = item
                    continue
                delta = str(item)
                if delta:
                    if first_token_ms is None:
                        first_token_ms = int((time.monotonic() - req_start) * 1000)
                    chunks.append(delta)
                    yield {
                        "event": "delta",
                        "data": json.dumps({"content": delta})
                    }

            full_text = "".join(chunks)
            latency_ms = int((time.monotonic() - req_start) * 1000)
            usage_dict = _finalize_usage(
                stream_messages,
                full_text,
                reported_usage,
                latency_ms=latency_ms,
                first_token_ms=first_token_ms,
            )

            saved_id = None
            if persisted_thread_id is not None and not persisted:
                persisted = True
                saved_id = await _persist_assistant_message_new_session(
                    stream_session_factory,
                    persisted_thread_id,
                    content=full_text,
                    paper_referenced=effective_paper_ref,
                    citations=effective_citations,
                    web_sources=effective_web_sources,
                    mode=effective_mode,
                    is_partial=False,
                    provider=resolved_provider_id,
                    model=active_model,
                    usage=usage_dict,
                )
            # Delete old assistant row (on regenerate) after the new row is persisted so IDs never collide and pre-delta errors preserve old output.
            await _run_before_save_once()

            yield {
                "event": "done",
                "data": json.dumps({
                    "status": "completed",
                    "message_id": saved_id,
                    "model": active_model,
                    "provider": resolved_provider_id,
                    "usage": usage_dict,
                    "context": {
                        "history_dropped": budget_report["history_dropped"],
                        "sources_dropped": budget_report["sources_dropped"],
                        "window": budget_report["window"],
                    },
                    "params": params_meta,
                })
            }
        except asyncio.CancelledError:
            if persisted_thread_id is not None and not persisted:
                persisted = True
                partial_text = "".join(chunks)
                partial_usage = _finalize_usage(
                    stream_messages,
                    partial_text,
                    None,
                    latency_ms=int((time.monotonic() - req_start) * 1000),
                    first_token_ms=first_token_ms,
                    force_estimated=True,
                )
                await asyncio.shield(
                    _persist_assistant_message_new_session(
                        stream_session_factory,
                        persisted_thread_id,
                        content=partial_text,
                        paper_referenced=effective_paper_ref,
                        citations=effective_citations,
                        web_sources=effective_web_sources,
                        mode=effective_mode,
                        is_partial=True,
                        provider=resolved_provider_id,
                        model=active_model,
                        usage=partial_usage,
                    )
                )
                if chunks:
                    await asyncio.shield(_run_before_save_once())
            raise
        except Exception as exc:
            logger.error("[ChatStream] Stream interrupted for thread %s: %s", persisted_thread_id, exc)
            has_partial = bool(chunks)
            if has_partial and persisted_thread_id is not None and not persisted:
                persisted = True
                partial_text = "".join(chunks)
                partial_usage = _finalize_usage(
                    stream_messages,
                    partial_text,
                    None,
                    latency_ms=int((time.monotonic() - req_start) * 1000),
                    first_token_ms=first_token_ms,
                    force_estimated=True,
                )
                await _persist_assistant_message_new_session(
                    stream_session_factory,
                    persisted_thread_id,
                    content=partial_text,
                    paper_referenced=effective_paper_ref,
                    citations=effective_citations,
                    web_sources=effective_web_sources,
                    mode=effective_mode,
                    is_partial=True,
                    provider=resolved_provider_id,
                    model=active_model,
                    usage=partial_usage,
                )
                await _run_before_save_once()
            chat_err = classify_provider_exception(exc, resolved_provider_id)
            yield {
                "event": "error",
                "data": json.dumps(chat_err.to_dict()),
            }
            yield {
                "event": "done",
                "data": json.dumps({"status": "partial" if has_partial else "error"}),
            }
    finally:
        if busy_thread_id:
            _ACTIVE_THREAD_GENERATIONS.discard(busy_thread_id)


@router.post("/stream")
async def chat_stream_endpoint(
    req: Union[ChatStreamRequest, List[ChatMessage]],
    model: Optional[str] = None,
    thread_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Stream LLM responses using Server-Sent Events (SSE). Accepts ChatStreamRequest JSON body or ChatMessage list."""
    paper_err: Optional[ChatError] = None
    if isinstance(req, list):
        messages = req
        model_name = model or ""
        provider_name = None
        req_thread_id = thread_id
        target_paper_ids = []
        target_paper_id = None
        paper_referenced = None
        citations = None
        web_sources = None
        mode = None
        temperature = None
        max_tokens = None
    else:
        messages = req.messages
        model_name = req.model or model or ""
        provider_name = req.provider
        req_thread_id = req.thread_id or thread_id
        target_paper_ids, paper_err = _resolve_paper_ids(req.paper_id, req.paper_ids)
        target_paper_id = target_paper_ids[0] if target_paper_ids else None
        paper_referenced = req.paper_referenced
        citations = req.citations
        web_sources = req.web_sources
        mode = req.mode if req.mode is not None else ("auto" if target_paper_ids else None)
        temperature = req.temperature
        max_tokens = req.max_tokens

    limit_err = validate_chat_request_limits(
        messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    preflight_error: Optional[ChatError] = paper_err or limit_err

    persisted_thread_id: Optional[str] = None
    if preflight_error is None:
        persisted_thread_id = await _validate_and_persist_user_message(
            db,
            req_thread_id,
            messages,
            paper_referenced=paper_referenced,
            mode=mode,
        )
    custom_instructions = await _load_thread_custom_instructions(db, persisted_thread_id)
    thread_workspace_id = await _load_thread_workspace_id(db, persisted_thread_id)
    stream_session_factory = (
        async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        if persisted_thread_id is not None and db.bind is not None
        else None
    )

    resolved_provider_id = _resolve_chat_provider_id(provider_name, model_name)
    provider = None
    active_model = model_name or ""

    if preflight_error is None and mode not in (None, "auto", "paper", "research"):
        preflight_error = ChatError(
            ChatErrorCode.invalid_request,
            f"Invalid chat mode '{mode}'. Must be one of: auto, paper, research.",
            provider=resolved_provider_id,
            retryable=False,
            http_status=400,
        )

    if preflight_error is None:
        try:
            resolved_provider_id, active_model, provider = await _resolve_chat_provider(
                provider_name, model_name
            )
        except Exception as exc:
            preflight_error = classify_provider_exception(exc, resolved_provider_id)

    return EventSourceResponse(
        stream_chat_turn(
            messages=messages,
            db=db,
            stream_session_factory=stream_session_factory,
            persisted_thread_id=persisted_thread_id,
            provider=provider,
            resolved_provider_id=resolved_provider_id,
            active_model=active_model,
            preflight_error=preflight_error,
            target_paper_id=target_paper_id,
            target_paper_ids=target_paper_ids,
            paper_referenced=paper_referenced,
            citations=citations,
            web_sources=web_sources,
            mode=mode,
            temperature=temperature,
            max_tokens=max_tokens,
            custom_instructions=custom_instructions,
            workspace_id=thread_workspace_id,
        )
    )


# ── Persistent Chat Threads & Messages API ───────────────────────────────────

MAX_THREAD_TITLE_LEN = 255


def _normalize_optional_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _thread_to_out(thread: ChatThreadModel) -> "ChatThreadOut":
    return ChatThreadOut(
        id=thread.id,
        client_id=thread.client_id,
        workspace_id=thread.workspace_id,
        title=thread.title,
        paper_id=thread.paper_id,
        system_prompt=thread.system_prompt,
        created_at=thread.created_at.isoformat() if thread.created_at else "",
        updated_at=thread.updated_at.isoformat() if thread.updated_at else "",
    )


def _message_to_out(msg: ChatMessageModel) -> "ChatMessageOut":
    mode_val = msg.mode
    is_partial = bool(mode_val and mode_val.split(":")[-1] == "partial")
    msg_usage = None
    if msg.latency_ms is not None or msg.prompt_tokens is not None or msg.completion_tokens is not None:
        msg_usage = _build_usage_dict(
            msg.prompt_tokens,
            msg.completion_tokens,
            msg.latency_ms,
            msg.first_token_ms,
            bool(msg.usage_estimated) if msg.usage_estimated is not None else False,
        )
    return ChatMessageOut(
        id=msg.id,
        thread_id=msg.thread_id,
        role=msg.role,
        content=msg.content or "",
        paper_referenced=msg.paper_referenced,
        citations=list(msg.citations_json or []),
        web_sources=list(msg.web_sources_json or []),
        mode=mode_val,
        is_partial=is_partial,
        feedback=msg.feedback,
        provider=msg.provider,
        model=msg.model,
        usage=msg_usage,
        created_at=msg.created_at.isoformat() if msg.created_at else "",
    )


async def _ensure_workspaces_exist(db: AsyncSession, workspace_ids: List[Optional[str]]) -> None:
    unique_ids = sorted({wid for wid in workspace_ids if wid})
    if not unique_ids:
        return
    result = await db.execute(select(WorkspaceModel.id).where(WorkspaceModel.id.in_(unique_ids)))
    found = set(result.scalars().all())
    missing = [wid for wid in unique_ids if wid not in found]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{missing[0]}' not found.",
        )


class ChatThreadOut(BaseModel):
    id: str
    client_id: Optional[str] = None
    workspace_id: Optional[str] = None
    title: str
    paper_id: Optional[str] = None
    system_prompt: Optional[str] = None
    created_at: str
    updated_at: str


class ChatThreadListOut(BaseModel):
    threads: List[ChatThreadOut]
    total: int
    limit: int
    offset: int


class ChatThreadCreate(BaseModel):
    title: Optional[str] = "New Chat"
    workspace_id: Optional[str] = None
    paper_id: Optional[str] = None
    client_id: Optional[str] = None
    system_prompt: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> str:
        if v is None:
            return "New Chat"
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Thread title cannot be empty.")
        if len(cleaned) > MAX_THREAD_TITLE_LEN:
            raise ValueError(f"Thread title cannot exceed {MAX_THREAD_TITLE_LEN} characters.")
        return cleaned

    @field_validator("system_prompt")
    @classmethod
    def validate_system_prompt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if len(cleaned) > MAX_THREAD_SYSTEM_PROMPT_CHARS:
            raise ValueError(
                f"Custom instructions cannot exceed {MAX_THREAD_SYSTEM_PROMPT_CHARS} characters."
            )
        return cleaned


class ChatThreadUpdate(BaseModel):
    title: Optional[str] = None
    system_prompt: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Thread title cannot be empty.")
        if len(cleaned) > MAX_THREAD_TITLE_LEN:
            raise ValueError(f"Thread title cannot exceed {MAX_THREAD_TITLE_LEN} characters.")
        return cleaned

    @field_validator("system_prompt")
    @classmethod
    def validate_system_prompt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if len(cleaned) > MAX_THREAD_SYSTEM_PROMPT_CHARS:
            raise ValueError(
                f"Custom instructions cannot exceed {MAX_THREAD_SYSTEM_PROMPT_CHARS} characters."
            )
        return cleaned


class ChatMessageOut(BaseModel):
    id: int
    thread_id: str
    role: str
    content: str
    paper_referenced: Optional[str] = None
    citations: List[Dict[str, Any]] = Field(default_factory=list)
    web_sources: List[Dict[str, Any]] = Field(default_factory=list)
    mode: Optional[str] = None
    is_partial: bool = False
    feedback: Optional[int] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    created_at: str


class ChatMessagesPageOut(BaseModel):
    thread_id: str
    messages: List[ChatMessageOut]
    has_more: bool
    next_before_id: Optional[int] = None
    limit: int


class LegacyChatMessageIn(BaseModel):
    role: str
    content: str = ""
    paper_referenced: Optional[str] = None
    citations: Optional[List[Dict[str, Any]]] = None
    web_sources: Optional[List[Dict[str, Any]]] = None
    mode: Optional[str] = None
    timestamp: Optional[datetime] = None
    created_at: Optional[datetime] = None

    @field_validator("role")
    @classmethod
    def validate_role(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Message role cannot be empty.")
        return cleaned


class LegacyChatThreadIn(BaseModel):
    id: Optional[str] = None
    client_id: Optional[str] = None
    workspace_id: Optional[str] = None
    title: Optional[str] = "New conversation"
    paper_id: Optional[str] = None
    messages: List[LegacyChatMessageIn] = Field(default_factory=list)
    createdAt: Optional[datetime] = None
    updatedAt: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def resolved_client_id(self) -> Optional[str]:
        return _normalize_optional_str(self.client_id) or _normalize_optional_str(self.id)

    def resolved_title(self) -> str:
        cleaned = (self.title or "").strip()
        if not cleaned:
            return "New conversation"
        return cleaned[:MAX_THREAD_TITLE_LEN]


class ChatThreadsImportRequest(BaseModel):
    workspace_id: Optional[str] = None
    threads: List[LegacyChatThreadIn]


class ChatThreadsImportOut(BaseModel):
    imported_count: int
    skipped_count: int
    imported: List[ChatThreadOut]
    skipped_client_ids: List[str]


@router.get("/threads", response_model=ChatThreadListOut)
async def list_chat_threads(
    workspace_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List chat threads for a workspace (or global threads when workspace_id is omitted), sorted newest first."""
    ws_id = _normalize_optional_str(workspace_id)
    condition = (
        ChatThreadModel.workspace_id.is_(None)
        if ws_id is None
        else ChatThreadModel.workspace_id == ws_id
    )

    total = (
        await db.execute(select(func.count(ChatThreadModel.id)).where(condition))
    ).scalar() or 0

    rows = (
        await db.execute(
            select(ChatThreadModel)
            .where(condition)
            .order_by(ChatThreadModel.updated_at.desc(), ChatThreadModel.id.desc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    return ChatThreadListOut(
        threads=[_thread_to_out(t) for t in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.post("/threads", response_model=ChatThreadOut, status_code=status.HTTP_201_CREATED)
async def create_chat_thread(
    req: ChatThreadCreate,
    db: AsyncSession = Depends(get_db),
):
    """Create a new persistent chat thread."""
    ws_id = _normalize_optional_str(req.workspace_id)
    client_id = _normalize_optional_str(req.client_id)
    paper_id = _normalize_optional_str(req.paper_id)

    await _ensure_workspaces_exist(db, [ws_id])

    if client_id is not None:
        existing = (
            await db.execute(
                select(ChatThreadModel.id).where(ChatThreadModel.client_id == client_id)
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Chat thread with client_id '{client_id}' already exists.",
            )

    now = utcnow()
    thread = ChatThreadModel(
        id=str(uuid.uuid4()),
        client_id=client_id,
        workspace_id=ws_id,
        title=req.title,
        paper_id=paper_id,
        system_prompt=req.system_prompt,
        created_at=now,
        updated_at=now,
    )
    db.add(thread)
    await db.commit()
    await db.refresh(thread)
    return _thread_to_out(thread)


@router.post("/threads/import", response_model=ChatThreadsImportOut)
async def import_chat_threads(
    req: ChatThreadsImportRequest,
    db: AsyncSession = Depends(get_db),
):
    """Bulk-import legacy localStorage chat threads using client_id, skipping already-imported threads."""
    default_ws_id = _normalize_optional_str(req.workspace_id)

    resolved_items: List[tuple[str, Optional[str], LegacyChatThreadIn]] = []
    for idx, item in enumerate(req.threads):
        cid = item.resolved_client_id()
        if not cid:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Thread at index {idx} is missing required 'id' or 'client_id'.",
            )
        ws_id = _normalize_optional_str(item.workspace_id) or default_ws_id
        resolved_items.append((cid, ws_id, item))

    await _ensure_workspaces_exist(db, [default_ws_id])

    per_thread_ws_ids = sorted({ws_id for _, ws_id, _ in resolved_items if ws_id})
    existing_ws_ids: set[str] = set()
    if per_thread_ws_ids:
        ws_rows = (
            await db.execute(select(WorkspaceModel.id).where(WorkspaceModel.id.in_(per_thread_ws_ids)))
        ).scalars().all()
        existing_ws_ids = set(ws_rows)

    resolved_items = [
        (cid, ws_id if (ws_id and ws_id in existing_ws_ids) else default_ws_id, item)
        for cid, ws_id, item in resolved_items
    ]

    candidate_cids = [cid for cid, _, _ in resolved_items]
    existing_cids: set[str] = set()
    if candidate_cids:
        existing_rows = (
            await db.execute(
                select(ChatThreadModel.client_id).where(ChatThreadModel.client_id.in_(candidate_cids))
            )
        ).scalars().all()
        existing_cids = {c for c in existing_rows if c is not None}

    imported_threads: List[ChatThreadModel] = []
    skipped_client_ids: List[str] = []
    seen_cids = set(existing_cids)

    for cid, ws_id, item in resolved_items:
        if cid in seen_cids:
            skipped_client_ids.append(cid)
            continue
        seen_cids.add(cid)

        now = utcnow()
        created_at = item.created_at or item.createdAt or now
        updated_at = item.updated_at or item.updatedAt or created_at

        thread = ChatThreadModel(
            id=str(uuid.uuid4()),
            client_id=cid,
            workspace_id=ws_id,
            title=item.resolved_title(),
            paper_id=_normalize_optional_str(item.paper_id),
            created_at=created_at,
            updated_at=updated_at,
        )
        for msg_in in item.messages:
            msg_created = msg_in.created_at or msg_in.timestamp or created_at
            thread.messages.append(
                ChatMessageModel(
                    role=msg_in.role,
                    content=msg_in.content,
                    paper_referenced=_normalize_optional_str(msg_in.paper_referenced),
                    citations_json=list(msg_in.citations or []),
                    web_sources_json=list(msg_in.web_sources or []),
                    mode=_normalize_optional_str(msg_in.mode),
                    created_at=msg_created,
                )
            )
        db.add(thread)
        imported_threads.append(thread)

    await db.commit()
    for thread in imported_threads:
        await db.refresh(thread)

    return ChatThreadsImportOut(
        imported_count=len(imported_threads),
        skipped_count=len(skipped_client_ids),
        imported=[_thread_to_out(t) for t in imported_threads],
        skipped_client_ids=skipped_client_ids,
    )


@router.patch("/threads/{thread_id}", response_model=ChatThreadOut)
async def rename_chat_thread(
    thread_id: str,
    req: ChatThreadUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Rename an existing chat thread."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat thread '{thread_id}' not found.",
        )
    if req.title is not None:
        thread.title = req.title
    if "system_prompt" in req.model_fields_set:
        thread.system_prompt = req.system_prompt
    thread.updated_at = utcnow()
    await db.commit()
    await db.refresh(thread)
    return _thread_to_out(thread)


@router.delete("/threads/{thread_id}")
async def delete_chat_thread(
    thread_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete a chat thread and cascade-delete its messages."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat thread '{thread_id}' not found.",
        )
    await db.delete(thread)
    await db.commit()
    return {"status": "deleted", "id": thread_id}


@router.get("/threads/{thread_id}/messages", response_model=ChatMessagesPageOut)
async def list_chat_thread_messages(
    thread_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    before_id: Optional[int] = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """List messages for a chat thread using cursor pagination, returned oldest-to-newest within each page."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat thread '{thread_id}' not found.",
        )

    stmt = select(ChatMessageModel).where(ChatMessageModel.thread_id == thread_id)
    if before_id is not None:
        stmt = stmt.where(ChatMessageModel.id < before_id)

    rows = (
        await db.execute(
            stmt.order_by(ChatMessageModel.id.desc()).limit(limit + 1)
        )
    ).scalars().all()

    has_more = len(rows) > limit
    page_desc = rows[:limit]
    page_asc = list(reversed(page_desc))
    next_before_id = page_asc[0].id if has_more and page_asc else None

    return ChatMessagesPageOut(
        thread_id=thread_id,
        messages=[_message_to_out(m) for m in page_asc],
        has_more=has_more,
        next_before_id=next_before_id,
        limit=limit,
    )


class RegenerateRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = None
    paper_id: Optional[str] = None
    paper_ids: Optional[List[str]] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class EditMessageRequest(BaseModel):
    content: str
    provider: Optional[str] = None
    model: Optional[str] = None
    mode: Optional[str] = None
    paper_id: Optional[str] = None
    paper_ids: Optional[List[str]] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class MessageFeedbackRequest(BaseModel):
    value: int
    comment: Optional[str] = None


def _acquire_thread_busy(thread_id: str) -> Optional[JSONResponse]:
    if thread_id in _ACTIVE_THREAD_GENERATIONS:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": "busy", "message": "A generation is already in progress for this thread."}},
        )
    _ACTIVE_THREAD_GENERATIONS.add(thread_id)
    return None


@router.post("/threads/{thread_id}/regenerate")
async def regenerate_chat_thread(
    thread_id: str,
    req: Optional[RegenerateRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """Re-run the last user turn in a thread via SSE, replacing the trailing assistant reply only after new output begins."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "not_found", "message": f"Chat thread '{thread_id}' not found."}},
        )

    rows = (
        await db.execute(
            select(ChatMessageModel)
            .where(ChatMessageModel.thread_id == thread_id)
            .order_by(ChatMessageModel.id.asc())
        )
    ).scalars().all()

    last_user_idx = -1
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].role == "user":
            last_user_idx = i
            break

    if last_user_idx == -1:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": "invalid_request", "message": "Nothing to regenerate"}},
        )

    busy_resp = _acquire_thread_busy(thread_id)
    if busy_resp is not None:
        return busy_resp

    body = req or RegenerateRequest()
    trailing_rows = rows[last_user_idx + 1 :]
    old_assistant_ids = [m.id for m in trailing_rows if m.role == "assistant"]
    last_assistant = next((m for m in reversed(trailing_rows) if m.role == "assistant"), None)

    stored_mode = None
    if last_assistant and last_assistant.mode:
        candidate_mode = last_assistant.mode.split(":")[0]
        if candidate_mode in ("auto", "paper", "research"):
            stored_mode = candidate_mode

    default_paper_ids = _paper_ids_from_citations(last_assistant.citations_json if last_assistant else None)
    if body.paper_ids is not None or body.paper_id is not None:
        target_paper_ids, paper_err = _resolve_paper_ids(body.paper_id, body.paper_ids)
    elif default_paper_ids:
        target_paper_ids, paper_err = default_paper_ids, None
    elif _normalize_optional_str(thread.paper_id):
        target_paper_ids, paper_err = [_normalize_optional_str(thread.paper_id)], None
    else:
        target_paper_ids, paper_err = [], None
    target_paper_id = target_paper_ids[0] if target_paper_ids else None
    effective_mode = body.mode if body.mode is not None else (stored_mode or ("auto" if target_paper_ids else None))

    if effective_mode not in (None, "auto", "paper", "research"):
        _ACTIVE_THREAD_GENERATIONS.discard(thread_id)
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": f"Invalid chat mode '{effective_mode}'."}},
        )

    history_messages = [
        ChatMessage(role=m.role, content=m.content or "")
        for m in rows[: last_user_idx + 1]
    ]

    stream_session_factory = (
        async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        if db.bind is not None
        else None
    )

    resolved_provider_id = _resolve_chat_provider_id(body.provider, body.model)
    limit_err = validate_chat_request_limits(
        None,
        temperature=body.temperature,
        max_tokens=body.max_tokens,
    )
    preflight_error: Optional[ChatError] = paper_err or limit_err
    provider = None
    active_model = body.model or ""

    if preflight_error is None:
        try:
            resolved_provider_id, active_model, provider = await _resolve_chat_provider(
                body.provider, body.model
            )
        except Exception as exc:
            preflight_error = classify_provider_exception(exc, resolved_provider_id)

    # Defer deleting the old assistant message until the new generation produces at least
    # one delta (or finishes) so a pre-token failure never leaves the thread without a reply.
    async def _delete_old_assistants() -> None:
        if not old_assistant_ids or stream_session_factory is None:
            return
        async with stream_session_factory() as del_session:
            await del_session.execute(
                delete(ChatMessageModel).where(ChatMessageModel.id.in_(old_assistant_ids))
            )
            await del_session.commit()

    return EventSourceResponse(
        stream_chat_turn(
            messages=history_messages,
            db=db,
            stream_session_factory=stream_session_factory,
            persisted_thread_id=thread_id,
            provider=provider,
            resolved_provider_id=resolved_provider_id,
            active_model=active_model,
            preflight_error=preflight_error,
            target_paper_id=target_paper_id,
            target_paper_ids=target_paper_ids,
            paper_referenced=last_assistant.paper_referenced if last_assistant else None,
            mode=effective_mode,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            custom_instructions=(thread.system_prompt or "").strip() or None,
            workspace_id=thread.workspace_id,
            on_before_save=_delete_old_assistants,
            busy_thread_id=thread_id,
        )
    )


@router.put("/messages/{message_id}")
async def edit_chat_message(
    message_id: int,
    req: EditMessageRequest,
    db: AsyncSession = Depends(get_db),
):
    """Atomically edit a user message, truncate later turns, update auto-derived title if applicable, and stream SSE."""
    cleaned_content = (req.content or "").strip()
    if not cleaned_content or len(cleaned_content) > 20000:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": "Message content must be 1 to 20000 characters."}},
        )

    msg = await db.get(ChatMessageModel, message_id)
    if not msg:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "not_found", "message": f"Chat message '{message_id}' not found."}},
        )
    if msg.role != "user":
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": "Only user messages can be edited."}},
        )

    thread = await db.get(ChatThreadModel, msg.thread_id)
    if not thread:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "not_found", "message": f"Chat thread '{msg.thread_id}' not found."}},
        )

    busy_resp = _acquire_thread_busy(thread.id)
    if busy_resp is not None:
        return busy_resp

    rows = (
        await db.execute(
            select(ChatMessageModel)
            .where(ChatMessageModel.thread_id == thread.id)
            .order_by(ChatMessageModel.id.asc())
        )
    ).scalars().all()

    next_asst = next((m for m in rows if m.id > msg.id and m.role == "assistant"), None)
    default_paper_ids = _paper_ids_from_citations(next_asst.citations_json if next_asst else None)
    if req.paper_ids is not None or req.paper_id is not None:
        target_paper_ids, paper_err = _resolve_paper_ids(req.paper_id, req.paper_ids)
    elif default_paper_ids:
        target_paper_ids, paper_err = default_paper_ids, None
    elif _normalize_optional_str(thread.paper_id):
        target_paper_ids, paper_err = [_normalize_optional_str(thread.paper_id)], None
    else:
        target_paper_ids, paper_err = [], None
    target_paper_id = target_paper_ids[0] if target_paper_ids else None

    effective_mode = req.mode if req.mode is not None else ("auto" if target_paper_ids else None)
    if effective_mode not in (None, "auto", "paper", "research"):
        _ACTIVE_THREAD_GENERATIONS.discard(thread.id)
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": f"Invalid chat mode '{effective_mode}'."}},
        )

    first_user_id = next((m.id for m in rows if m.role == "user"), None)
    old_content = msg.content or ""
    prior_messages = [
        ChatMessage(role=m.role, content=m.content or "")
        for m in rows
        if m.id < msg.id
    ]
    history_messages = [*prior_messages, ChatMessage(role="user", content=cleaned_content)]

    # Atomically update message, delete later messages, and re-derive auto title if applicable
    msg.content = cleaned_content
    await db.execute(
        delete(ChatMessageModel).where(
            ChatMessageModel.thread_id == thread.id,
            ChatMessageModel.id > msg.id,
        )
    )
    if first_user_id == msg.id:
        cur_title = (thread.title or "").strip()
        if cur_title.lower() in DEFAULT_THREAD_TITLES or cur_title == _derive_thread_title(old_content):
            thread.title = _derive_thread_title(cleaned_content)
    thread.updated_at = utcnow()
    await db.commit()

    stream_session_factory = (
        async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        if db.bind is not None
        else None
    )

    resolved_provider_id = _resolve_chat_provider_id(req.provider, req.model)
    limit_err = validate_chat_request_limits(
        None,
        temperature=req.temperature,
        max_tokens=req.max_tokens,
    )
    preflight_error: Optional[ChatError] = paper_err or limit_err
    provider = None
    active_model = req.model or ""

    if preflight_error is None:
        try:
            resolved_provider_id, active_model, provider = await _resolve_chat_provider(
                req.provider, req.model
            )
        except Exception as exc:
            preflight_error = classify_provider_exception(exc, resolved_provider_id)

    return EventSourceResponse(
        stream_chat_turn(
            messages=history_messages,
            db=db,
            stream_session_factory=stream_session_factory,
            persisted_thread_id=thread.id,
            provider=provider,
            resolved_provider_id=resolved_provider_id,
            active_model=active_model,
            preflight_error=preflight_error,
            target_paper_id=target_paper_id,
            target_paper_ids=target_paper_ids,
            mode=effective_mode,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            custom_instructions=(thread.system_prompt or "").strip() or None,
            workspace_id=thread.workspace_id,
            busy_thread_id=thread.id,
        )
    )


class SuggestionsRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    count: int = Field(default=3, ge=1, le=5)


@router.post("/messages/{message_id}/suggestions")
async def suggest_followups_for_message(
    message_id: int,
    req: Optional[SuggestionsRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """Best-effort follow-up question suggestions for an assistant message (never 500 on provider issues)."""
    body = req or SuggestionsRequest()
    res = await db.execute(select(ChatMessageModel).where(ChatMessageModel.id == message_id))
    msg = res.scalar_one_or_none()
    if msg is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "invalid_request", "message": f"Message '{message_id}' not found"}},
        )
    if msg.role != "assistant" or not (msg.content or "").strip():
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "Suggestions are only supported for non-empty assistant messages.",
                }
            },
        )

    if should_skip_suggestions(msg.content, msg.mode):
        return {"suggestions": [], "source": "fallback", "error": None}

    # Find the last user message before this assistant message in the same thread
    prev_user_res = await db.execute(
        select(ChatMessageModel.content)
        .where(
            ChatMessageModel.thread_id == msg.thread_id,
            ChatMessageModel.role == "user",
            ChatMessageModel.id < msg.id,
        )
        .order_by(ChatMessageModel.id.desc())
        .limit(1)
    )
    last_user_question = prev_user_res.scalar_one_or_none() or ""

    req_provider = body.provider or msg.provider
    req_model = body.model or msg.model
    try:
        effective_provider_id, active_model, provider = await _resolve_chat_provider(
            req_provider, req_model
        )
    except ChatError as chat_err:
        from src.chat.suggestions import build_template_fallback, extract_cited_paper_titles

        titles = extract_cited_paper_titles(msg.citations_json)
        return {
            "suggestions": build_template_fallback(titles, body.count),
            "source": "fallback",
            "error": {"code": chat_err.code.value, "message": chat_err.message},
        }
    except Exception as exc:
        from src.chat.suggestions import build_template_fallback, extract_cited_paper_titles

        chat_err = classify_provider_exception(exc, req_provider or "unknown")
        titles = extract_cited_paper_titles(msg.citations_json)
        return {
            "suggestions": build_template_fallback(titles, body.count),
            "source": "fallback",
            "error": {"code": chat_err.code.value, "message": chat_err.message},
        }

    return await generate_suggestions(
        message_id=msg.id,
        answer_content=msg.content,
        answer_mode=msg.mode,
        citations=msg.citations_json,
        last_user_question=last_user_question,
        count=body.count,
        provider_id=effective_provider_id,
        model_name=active_model,
        provider=provider,
    )


@router.post("/messages/{message_id}/feedback")
async def submit_message_feedback(
    message_id: int,
    req: MessageFeedbackRequest,
    db: AsyncSession = Depends(get_db),
):
    """Store or clear thumbs up/down feedback (1 | -1 | 0) and optional comment on an assistant message."""
    if req.value not in (-1, 0, 1):
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": "Feedback value must be 1, -1, or 0."}},
        )
    if req.comment is not None and len(req.comment) > 1000:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": "Comment cannot exceed 1000 characters."}},
        )

    msg = await db.get(ChatMessageModel, message_id)
    if not msg:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "not_found", "message": f"Chat message '{message_id}' not found."}},
        )
    if msg.role != "assistant":
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "invalid_request", "message": "Feedback is only supported on assistant messages."}},
        )

    if req.value == 0:
        msg.feedback = None
        msg.feedback_comment = None
    else:
        msg.feedback = req.value
        msg.feedback_comment = req.comment.strip() if (req.comment and req.comment.strip()) else None

    await db.commit()
    return {
        "id": msg.id,
        "feedback": msg.feedback,
        "comment": msg.feedback_comment,
    }


@router.get("/threads/{thread_id}/usage")
async def get_chat_thread_usage(
    thread_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Aggregate token usage and average latency across assistant messages in a thread."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Chat thread '{thread_id}' not found.",
        )

    rows = (
        await db.execute(
            select(ChatMessageModel).where(
                ChatMessageModel.thread_id == thread_id,
                ChatMessageModel.role == "assistant",
            )
        )
    ).scalars().all()

    prompt_sum = sum(m.prompt_tokens or 0 for m in rows)
    completion_sum = sum(m.completion_tokens or 0 for m in rows)
    any_estimated = any(bool(m.usage_estimated) for m in rows)
    latencies = [m.latency_ms for m in rows if m.latency_ms is not None]
    avg_latency = int(sum(latencies) / len(latencies)) if latencies else None

    return {
        "messages": len(rows),
        "prompt_tokens": prompt_sum,
        "completion_tokens": completion_sum,
        "estimated": any_estimated,
        "avg_latency_ms": avg_latency,
    }

