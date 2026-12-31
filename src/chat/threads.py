"""
src/chat/threads.py
File use: Chat thread/message SQLite persistence helpers and Pydantic schemas.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional
from fastapi import HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.chat.limits import MAX_THREAD_SYSTEM_PROMPT_CHARS
from src.core.logger import logger
from src.core.models import ChatMessageModel, ChatThreadModel, WorkspaceModel, utcnow
from src.providers.base import ChatMessage

DEFAULT_THREAD_TITLES = {"", "new chat", "new conversation"}
MAX_THREAD_TITLE_LEN = 255


def _normalize_optional_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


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
