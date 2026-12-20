"""
src/api/routes_chat.py
File use: FastAPI router for Research Chat (/api/v1/chat/*): synchronous RAG/LLM messaging, SSE streaming, and SQLite thread/message CRUD.
- _resolve_chat_provider_id: Selects provider ID from explicit request field, model name hint, or global default.
- _derive_thread_title / _validate_and_persist_user_message / _persist_assistant_message: Persist chat turns and auto-title new threads.
- chat_message_endpoint (POST /api/v1/chat/message): Runs PaperRAGService or LLM completion, returning structured ChatError JSON on failure and no_relevant_information guard in paper mode.
- chat_stream_endpoint (POST /api/v1/chat/stream): Streams SSE delta/done events and emits structured error + done events on provider/credential failures without leaking exceptions.
- list_chat_threads / create_chat_thread / import_chat_threads / rename_chat_thread / delete_chat_thread / list_chat_thread_messages: Manage persistent threads and paginated messages.
"""

import asyncio
import json
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Union
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import EventSourceResponse
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.chat.history import select_history
from src.core.config import settings
from src.core.database import get_db
from src.core.logger import logger
from src.core.models import ChatMessageModel, ChatThreadModel, WorkspaceModel, utcnow
from src.providers.base import BaseLLMProvider, ChatMessage
from src.providers.factory import get_llm_provider, instantiate_llm_provider
from src.rag.service import PaperRAGService

_DEFAULT_GET_LLM_PROVIDER = get_llm_provider

router = APIRouter(prefix="/api/v1/chat", tags=["Workbench Chat & Streaming"])
rag_service = PaperRAGService()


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


class ResearchChatResponse(BaseModel):
    response: str
    paper_referenced: Optional[str] = None
    citations: Optional[List[Dict[str, Any]]] = None
    web_sources: Optional[List[Dict[str, Any]]] = None
    external_search_used: bool = False
    mode: str = "auto"
    status: str = "success"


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
) -> Optional[int]:
    """Persist an assistant message, bump thread.updated_at, and return the saved message ID."""
    thread = await db.get(ChatThreadModel, thread_id)
    if not thread:
        logger.warning("[ChatPersist] Thread %s disappeared before assistant message save.", thread_id)
        return None

    norm_mode = _normalize_optional_str(mode)
    effective_mode = (f"{norm_mode}:partial" if norm_mode else "partial") if is_partial else norm_mode
    now = utcnow()
    msg_row = ChatMessageModel(
        thread_id=thread_id,
        role="assistant",
        content=content,
        paper_referenced=_normalize_optional_str(paper_referenced),
        citations_json=list(citations or []),
        web_sources_json=list(web_sources or []),
        mode=effective_mode,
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
    persisted_thread_id = await _validate_and_persist_user_message(
        db,
        req.thread_id,
        req.messages,
        paper_referenced=req.paper_title,
        mode=req.mode,
    )

    response_obj: Optional[ResearchChatResponse] = None
    target_provider_id = _resolve_chat_provider_id(req.provider, req.model)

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
                )
                if rag_res.status == "success":
                    response_obj = ResearchChatResponse(
                        response=rag_res.answer,
                        paper_referenced=rag_res.paper_title or req.paper_title,
                        citations=[c.dict() if hasattr(c, "dict") else dict(c) for c in rag_res.citations],
                        web_sources=[w.dict() if hasattr(w, "dict") else dict(w) for w in rag_res.web_sources],
                        external_search_used=rag_res.external_search_used,
                        mode=rag_res.mode,
                        status="success",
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
                        )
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

        augmented_messages.append(ChatMessage(role="system", content="\n".join(context_parts)))

        for m in req.messages:
            augmented_messages.append(m)

        try:
            reply = await provider.complete(augmented_messages, model=req.model or getattr(provider, "model", None), json_mode=False)
            # Clean JSON wrappers if LLM returned JSON formatted text
            if reply.strip().startswith("{"):
                try:
                    data = json.loads(reply)
                    if isinstance(data, dict):
                        reply = data.get("response") or data.get("summary") or data.get("message") or reply
                except Exception:
                    pass
            response_obj = ResearchChatResponse(
                response=reply,
                paper_referenced=req.paper_title,
                mode=req.mode or "auto",
                status="success",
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
            )
        except SQLAlchemyError as exc:
            await db.rollback()
            logger.error("[ChatPersist] Failed to save assistant message for thread %s: %s", persisted_thread_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist assistant chat message.",
            ) from exc

    return response_obj


@router.post("/stream")
async def chat_stream_endpoint(
    req: Union[ChatStreamRequest, List[ChatMessage]],
    model: Optional[str] = None,
    thread_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Stream LLM responses using Server-Sent Events (SSE). Accepts ChatStreamRequest JSON body or ChatMessage list."""
    if isinstance(req, list):
        messages = req
        model_name = model or ""
        provider_name = None
        req_thread_id = thread_id
        target_paper_id = None
        paper_referenced = None
        citations = None
        web_sources = None
        mode = "auto"
    else:
        messages = req.messages
        model_name = req.model or model or ""
        provider_name = req.provider
        req_thread_id = req.thread_id or thread_id
        raw_paper_ids = [p.strip() for p in (req.paper_ids or []) if p and p.strip()]
        if len(raw_paper_ids) > 1:
            logger.warning("[ChatStream] Multiple paper_ids provided (%d); using primary paper_id='%s' (multi-paper RAG not yet enabled)", len(raw_paper_ids), raw_paper_ids[0])
        target_paper_id = _normalize_optional_str(req.paper_id) or (raw_paper_ids[0] if raw_paper_ids else None)
        paper_referenced = req.paper_referenced
        citations = req.citations
        web_sources = req.web_sources
        mode = req.mode if req.mode is not None else ("auto" if target_paper_id else None)

    persisted_thread_id = await _validate_and_persist_user_message(
        db,
        req_thread_id,
        messages,
        paper_referenced=paper_referenced,
        mode=mode,
    )
    stream_session_factory = (
        async_sessionmaker(bind=db.bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)
        if persisted_thread_id is not None and db.bind is not None
        else None
    )

    resolved_provider_id = _resolve_chat_provider_id(provider_name, model_name)
    preflight_error: Optional[ChatError] = None
    provider = None
    active_model = model_name or ""

    if mode not in (None, "auto", "paper", "research"):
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

    async def event_generator():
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

        if target_paper_id:
            user_msgs = [m for m in messages if m.role == "user"]
            latest_query = user_msgs[-1].content if user_msgs else ""
            rag_history = select_history(messages)
            status_queue: asyncio.Queue = asyncio.Queue()

            async def _on_status(stage: str, msg_text: str) -> None:
                await status_queue.put({"stage": stage, "message": msg_text})

            async def _run_prepare():
                return await rag_service.prepare(
                    question=latest_query,
                    paper_id=target_paper_id,
                    db=db,
                    mode=mode or "auto",
                    on_status=_on_status,
                    history=rag_history,
                    provider_name=resolved_provider_id,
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
                    ChatErrorCode.provider_error,
                    "Couldn't read the paper context",
                    provider=resolved_provider_id,
                    retryable=True,
                    http_status=500,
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

            if prepared.status == "no_relevant_information":
                yield {
                    "event": "sources",
                    "data": json.dumps({
                        "citations": [],
                        "web_sources": [],
                        "mode_used": prepared.mode_used,
                        "router_reason": prepared.router_reason,
                    }),
                }
                guard_text = "I couldn't find enough information about this in the paper."
                yield {"event": "delta", "data": json.dumps({"content": guard_text})}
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
                    )
                yield {
                    "event": "done",
                    "data": json.dumps({
                        "status": "completed",
                        "message_id": saved_id,
                        "model": active_model,
                        "provider": resolved_provider_id,
                    }),
                }
                return

            yield {
                "event": "sources",
                "data": json.dumps({
                    "citations": effective_citations,
                    "web_sources": effective_web_sources,
                    "mode_used": prepared.mode_used,
                    "router_reason": prepared.router_reason,
                }),
            }
            yield {
                "event": "status",
                "data": json.dumps({"stage": "generating", "message": "Generating answer..."}),
            }
            stream_messages = prepared.messages

        try:
            async for delta in provider.stream_chat(stream_messages, model=active_model):
                chunks.append(delta)
                yield {
                    "event": "delta",
                    "data": json.dumps({"content": delta})
                }

            saved_id = None
            if persisted_thread_id is not None and not persisted:
                persisted = True
                saved_id = await _persist_assistant_message_new_session(
                    stream_session_factory,
                    persisted_thread_id,
                    content="".join(chunks),
                    paper_referenced=effective_paper_ref,
                    citations=effective_citations,
                    web_sources=effective_web_sources,
                    mode=effective_mode,
                    is_partial=False,
                )

            yield {
                "event": "done",
                "data": json.dumps({
                    "status": "completed",
                    "message_id": saved_id,
                    "model": active_model,
                    "provider": resolved_provider_id,
                })
            }
        except asyncio.CancelledError:
            if persisted_thread_id is not None and not persisted:
                persisted = True
                await asyncio.shield(
                    _persist_assistant_message_new_session(
                        stream_session_factory,
                        persisted_thread_id,
                        content="".join(chunks),
                        paper_referenced=effective_paper_ref,
                        citations=effective_citations,
                        web_sources=effective_web_sources,
                        mode=effective_mode,
                        is_partial=True,
                    )
                )
            raise
        except Exception as exc:
            logger.error("[ChatStream] Stream interrupted for thread %s: %s", persisted_thread_id, exc)
            has_partial = bool(chunks)
            if has_partial and persisted_thread_id is not None and not persisted:
                persisted = True
                await _persist_assistant_message_new_session(
                    stream_session_factory,
                    persisted_thread_id,
                    content="".join(chunks),
                    paper_referenced=effective_paper_ref,
                    citations=effective_citations,
                    web_sources=effective_web_sources,
                    mode=effective_mode,
                    is_partial=True,
                )
            chat_err = classify_provider_exception(exc, resolved_provider_id)
            yield {
                "event": "error",
                "data": json.dumps(chat_err.to_dict()),
            }
            yield {
                "event": "done",
                "data": json.dumps({"status": "partial" if has_partial else "error"}),
            }

    return EventSourceResponse(event_generator())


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
        created_at=thread.created_at.isoformat() if thread.created_at else "",
        updated_at=thread.updated_at.isoformat() if thread.updated_at else "",
    )


def _message_to_out(msg: ChatMessageModel) -> "ChatMessageOut":
    mode_val = msg.mode
    is_partial = bool(mode_val and mode_val.split(":")[-1] == "partial")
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


class ChatThreadUpdate(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Thread title cannot be empty.")
        if len(cleaned) > MAX_THREAD_TITLE_LEN:
            raise ValueError(f"Thread title cannot exceed {MAX_THREAD_TITLE_LEN} characters.")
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
    thread.title = req.title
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

