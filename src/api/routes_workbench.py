import uuid
from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import String, cast, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from src.core.database import get_db
from src.core.models import (
    ArtifactModel,
    ChatMessageModel,
    ChatThreadModel,
    LibraryPaperModel,
    ProjectModel,
    SessionModel,
    WorkspaceMemoryModel,
    WorkspaceModel,
    WorkspacePaperModel,
    utcnow,
)

router = APIRouter(prefix="/api/v1/workbench", tags=["Science Workbench"])

class WorkspaceCreate(BaseModel):
    title: str
    description: Optional[str] = ""

class WorkspaceUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    state_json: Optional[dict] = None

class WorkspaceOut(BaseModel):
    id: str
    title: str
    description: str
    created_at: str
    state_json: Optional[dict] = {}

class ProjectCreate(BaseModel):
    title: str
    description: Optional[str] = ""

class ProjectOut(BaseModel):
    id: str
    title: str
    description: str

class SessionOut(BaseModel):
    id: str
    project_id: Optional[str] = None
    query: str
    status: str
    state_json: Optional[Dict[str, Any]] = None
    created_at: Optional[str] = None

class SessionActiveUpdate(BaseModel):
    query: Optional[str] = None
    session_id: Optional[str] = None
    seed_paper: Optional[Dict[str, Any]] = None
    state_json: Optional[Dict[str, Any]] = None

@router.get("/projects", response_model=List[ProjectOut])
async def list_projects(db: AsyncSession = Depends(get_db)):
    """List all science workbench projects."""
    result = await db.execute(select(ProjectModel))
    projects = result.scalars().all()
    return [ProjectOut(id=p.id, title=p.title, description=p.description or "") for p in projects]

@router.post("/projects", response_model=ProjectOut)
async def create_project(req: ProjectCreate, db: AsyncSession = Depends(get_db)):
    """Create a new workbench project."""
    project = ProjectModel(
        id=f"proj-{uuid.uuid4().hex[:8]}",
        title=req.title,
        description=req.description or ""
    )
    db.add(project)
    await db.commit()
    return ProjectOut(id=project.id, title=project.title, description=project.description)

@router.get("/sessions", response_model=List[SessionOut])
async def list_sessions(db: AsyncSession = Depends(get_db)):
    """List all research sessions stored in SQLite, sorted newest first and deduplicated by query."""
    result = await db.execute(select(SessionModel).order_by(SessionModel.created_at.desc()))
    sessions = result.scalars().all()
    
    seen_queries = set()
    unique_sessions = []
    ignored_dummy_queries = {"string", "test", "dummy", "null", "undefined", "foo", "bar"}
    for s in sessions:
        q_norm = (s.query or "").strip().lower()
        if q_norm and q_norm not in ignored_dummy_queries and q_norm not in seen_queries:
            seen_queries.add(q_norm)
            unique_sessions.append(
                SessionOut(
                    id=s.id,
                    project_id=s.project_id,
                    query=s.query,
                    status=s.status,
                    state_json=s.state_json or {},
                    created_at=s.created_at.isoformat() if s.created_at else None,
                )
            )
    return unique_sessions

@router.get("/sessions/active", response_model=Optional[SessionOut])
async def get_active_session(request: Request, db: AsyncSession = Depends(get_db)):
    """Fetch the active research session (from session cookie or newest SQLite record)."""
    active_id = None
    if hasattr(request, "session"):
        active_id = request.session.get("session_id")
    
    if active_id:
        sess = await db.get(SessionModel, active_id)
        if sess:
            return SessionOut(
                id=sess.id,
                project_id=sess.project_id,
                query=sess.query,
                status=sess.status,
                state_json=sess.state_json or {},
                created_at=sess.created_at.isoformat() if sess.created_at else None,
            )
            
    # Fallback: Latest active research session
    result = await db.execute(select(SessionModel).order_by(SessionModel.created_at.desc()).limit(1))
    latest = result.scalar_one_or_none()
    if latest:
        return SessionOut(
            id=latest.id,
            project_id=latest.project_id,
            query=latest.query,
            status=latest.status,
            state_json=latest.state_json or {},
            created_at=latest.created_at.isoformat() if latest.created_at else None,
        )
    return None

@router.post("/sessions/active", response_model=SessionOut)
async def set_active_session(req: SessionActiveUpdate, request: Request, db: AsyncSession = Depends(get_db)):
    """Set or update the active research session with query and seed paper."""
    sid = req.session_id or (request.session.get("session_id") if hasattr(request, "session") else None) or f"sess-{uuid.uuid4().hex[:8]}"
    existing = await db.get(SessionModel, sid)
    
    current_state = dict(existing.state_json or {}) if existing else {}
    if req.state_json:
        current_state.update(req.state_json)
    if req.seed_paper:
        current_state["seed_paper"] = req.seed_paper
        
    query_text = req.query.strip() if req.query else (existing.query if existing else "Research Exploration")
    
    if not existing:
        existing = SessionModel(
            id=sid,
            query=query_text,
            status="active",
            state_json=current_state,
        )
        db.add(existing)
    else:
        if req.query:
            existing.query = req.query.strip()
        existing.state_json = current_state
        
    await db.commit()
    
    if hasattr(request, "session"):
        request.session["session_id"] = sid
        request.session["active_query"] = existing.query
        if current_state.get("seed_paper"):
            request.session["seed_paper"] = current_state["seed_paper"]
            
    return SessionOut(
        id=existing.id,
        project_id=existing.project_id,
        query=existing.query,
        status=existing.status,
        state_json=existing.state_json or {},
        created_at=existing.created_at.isoformat() if existing.created_at else None,
    )

@router.get("/sessions/{session_id}", response_model=SessionOut)
async def get_session_by_id(session_id: str, db: AsyncSession = Depends(get_db)):
    """Fetch details of a specific research session."""
    sess = await db.get(SessionModel, session_id)
    if not sess:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found.")
    return SessionOut(
        id=sess.id,
        project_id=sess.project_id,
        query=sess.query,
        status=sess.status,
        state_json=sess.state_json or {},
        created_at=sess.created_at.isoformat() if sess.created_at else None,
    )

@router.get("/artifacts/{session_id}")
async def list_session_artifacts(session_id: str, db: AsyncSession = Depends(get_db)):
    """List generated artifacts for a given research session."""
    result = await db.execute(select(ArtifactModel).where(ArtifactModel.session_id == session_id))
    artifacts = result.scalars().all()
    return [{"id": a.id, "kind": a.kind, "label": a.label, "path": a.path, "content": a.content} for a in artifacts]

@router.get("/workspaces", response_model=List[WorkspaceOut])
async def list_workspaces(db: AsyncSession = Depends(get_db)):
    """List all user research workspaces, sorted newest first."""
    result = await db.execute(select(WorkspaceModel).order_by(WorkspaceModel.created_at.desc()))
    workspaces = result.scalars().all()
    return [
        WorkspaceOut(
            id=w.id,
            title=w.title,
            description=w.description or "",
            created_at=w.created_at.isoformat() if w.created_at else "",
            state_json=w.state_json or {},
        )
        for w in workspaces
    ]

@router.post("/workspaces", response_model=WorkspaceOut)
async def create_workspace(req: WorkspaceCreate, db: AsyncSession = Depends(get_db)):
    """Create a new research workspace."""
    if not req.title.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Workspace title cannot be empty.")

    ws = WorkspaceModel(
        id=f"ws-{uuid.uuid4().hex[:8]}",
        title=req.title.strip(),
        description=req.description.strip() if req.description else "",
        state_json={},
    )
    db.add(ws)
    await db.commit()
    return WorkspaceOut(
        id=ws.id,
        title=ws.title,
        description=ws.description or "",
        created_at=ws.created_at.isoformat() if ws.created_at else "",
        state_json=ws.state_json or {},
    )

@router.get("/workspaces/{workspace_id}", response_model=WorkspaceOut)
async def get_workspace(workspace_id: str, db: AsyncSession = Depends(get_db)):
    """Fetch details for a specific research workspace."""
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Workspace '{workspace_id}' not found.")
    return WorkspaceOut(
        id=ws.id,
        title=ws.title,
        description=ws.description or "",
        created_at=ws.created_at.isoformat() if ws.created_at else "",
        state_json=ws.state_json or {},
    )

@router.patch("/workspaces/{workspace_id}", response_model=WorkspaceOut)
async def update_workspace(workspace_id: str, req: WorkspaceUpdate, db: AsyncSession = Depends(get_db)):
    """Update a research workspace title, description, or archived state."""
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Workspace '{workspace_id}' not found.")
    if req.title is not None and req.title.strip():
        ws.title = req.title.strip()
    if req.description is not None:
        ws.description = req.description.strip()
    if req.state_json is not None:
        current_state = dict(ws.state_json or {})
        current_state.update(req.state_json)
        ws.state_json = current_state
    await db.commit()
    await db.refresh(ws)
    return WorkspaceOut(
        id=ws.id,
        title=ws.title,
        description=ws.description or "",
        created_at=ws.created_at.isoformat() if ws.created_at else "",
        state_json=ws.state_json or {},
    )

@router.delete("/workspaces/{workspace_id}")
async def delete_workspace(workspace_id: str, db: AsyncSession = Depends(get_db)):
    """Delete a research workspace and cascade delete its memories, threads, novelty runs/ideas/proposals, and orphaned library papers."""
    from sqlalchemy import text as sa_text

    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Workspace '{workspace_id}' not found.")

    # 1. Collect paper ids linked to this workspace before deleting the join rows
    linked_res = await db.execute(
        select(WorkspacePaperModel.paper_id).where(WorkspacePaperModel.workspace_id == workspace_id)
    )
    linked_paper_ids = [r[0] for r in linked_res.fetchall()]

    await db.execute(delete(WorkspaceMemoryModel).where(WorkspaceMemoryModel.workspace_id == workspace_id))
    await db.execute(delete(WorkspacePaperModel).where(WorkspacePaperModel.workspace_id == workspace_id))

    # 2. Delete library papers that belonged to this workspace and now have zero remaining links
    orphan_papers_deleted = 0
    for pid in linked_paper_ids:
        still_linked = await db.execute(
            select(WorkspacePaperModel.paper_id).where(WorkspacePaperModel.paper_id == pid).limit(1)
        )
        if still_linked.first() is None:
            res = await db.execute(delete(LibraryPaperModel).where(LibraryPaperModel.id == pid))
            orphan_papers_deleted += int(res.rowcount or 0)

    # 3. Delete chat threads and their messages for this workspace
    thread_res = await db.execute(
        select(ChatThreadModel.id).where(ChatThreadModel.workspace_id == workspace_id)
    )
    thread_ids = [r[0] for r in thread_res.fetchall()]
    if thread_ids:
        await db.execute(delete(ChatMessageModel).where(ChatMessageModel.thread_id.in_(thread_ids)))
        await db.execute(delete(ChatThreadModel).where(ChatThreadModel.id.in_(thread_ids)))

    # 4. Delete novelty v2 runs/ideas/proposals for this workspace (tables may not exist yet)
    for stmt in (
        "DELETE FROM novelty_proposals_v2 WHERE run_id IN (SELECT id FROM novelty_runs WHERE workspace_id = :wid)",
        "DELETE FROM novelty_ideas WHERE workspace_id = :wid OR run_id IN (SELECT id FROM novelty_runs WHERE workspace_id = :wid)",
        "DELETE FROM novelty_runs WHERE workspace_id = :wid",
    ):
        try:
            await db.execute(sa_text(stmt), {"wid": workspace_id})
        except Exception:
            pass

    await db.delete(ws)
    await db.commit()
    return {
        "status": "deleted",
        "workspace_id": workspace_id,
        "orphan_papers_deleted": orphan_papers_deleted,
        "threads_deleted": len(thread_ids),
    }

# ── Workspace Long-Term Research Memory & Hypotheses Ledger ─────────────────

class WorkspaceMemoryCreate(BaseModel):
    category: str  # decision, hypothesis, constraint, finding
    title: str
    content: str
    status: Optional[str] = "active"
    provenance_source: Optional[str] = None

class WorkspaceMemoryUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    status: Optional[str] = None
    category: Optional[str] = None

class WorkspaceMemoryOut(BaseModel):
    id: str
    workspace_id: str
    category: str
    title: str
    content: str
    status: str
    provenance_source: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None

@router.get("/workspaces/{workspace_id}/memories", response_model=List[WorkspaceMemoryOut])
async def list_workspace_memories(
    workspace_id: str,
    category: Optional[str] = None,
    status_filter: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """List categorized research memories (decisions, hypotheses, constraints, findings) for a workspace."""
    stmt = select(WorkspaceMemoryModel).where(WorkspaceMemoryModel.workspace_id == workspace_id)
    if category:
        stmt = stmt.where(WorkspaceMemoryModel.category == category)
    if status_filter:
        stmt = stmt.where(WorkspaceMemoryModel.status == status_filter)
    stmt = stmt.order_by(WorkspaceMemoryModel.created_at.desc())
    
    result = await db.execute(stmt)
    memories = result.scalars().all()
    return [
        WorkspaceMemoryOut(
            id=m.id,
            workspace_id=m.workspace_id,
            category=m.category,
            title=m.title,
            content=m.content,
            status=m.status,
            provenance_source=m.provenance_source,
            created_at=m.created_at.isoformat() if m.created_at else None,
            updated_at=m.updated_at.isoformat() if m.updated_at else None,
        )
        for m in memories
    ]

@router.post("/workspaces/{workspace_id}/memories", response_model=WorkspaceMemoryOut)
async def create_workspace_memory(
    workspace_id: str,
    req: WorkspaceMemoryCreate,
    db: AsyncSession = Depends(get_db),
):
    """Add a new research decision, hypothesis, constraint, or finding to workspace memory."""
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Workspace '{workspace_id}' not found.")

    mem_id = f"mem-{uuid.uuid4().hex[:8]}"
    memory = WorkspaceMemoryModel(
        id=mem_id,
        workspace_id=workspace_id,
        category=req.category.lower().strip(),
        title=req.title.strip(),
        content=req.content.strip(),
        status=req.status or "active",
        provenance_source=req.provenance_source,
    )
    db.add(memory)
    await db.commit()
    return WorkspaceMemoryOut(
        id=memory.id,
        workspace_id=memory.workspace_id,
        category=memory.category,
        title=memory.title,
        content=memory.content,
        status=memory.status,
        provenance_source=memory.provenance_source,
        created_at=memory.created_at.isoformat() if memory.created_at else None,
        updated_at=memory.updated_at.isoformat() if memory.updated_at else None,
    )

@router.put("/workspaces/{workspace_id}/memories/{memory_id}", response_model=WorkspaceMemoryOut)
async def update_workspace_memory(
    workspace_id: str,
    memory_id: str,
    req: WorkspaceMemoryUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Update status, title, or content of a workspace memory."""
    mem = await db.get(WorkspaceMemoryModel, memory_id)
    if not mem or mem.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Memory '{memory_id}' not found.")

    if req.title is not None:
        mem.title = req.title.strip()
    if req.content is not None:
        mem.content = req.content.strip()
    if req.status is not None:
        mem.status = req.status.strip()
    if req.category is not None:
        mem.category = req.category.strip()

    await db.commit()
    return WorkspaceMemoryOut(
        id=mem.id,
        workspace_id=mem.workspace_id,
        category=mem.category,
        title=mem.title,
        content=mem.content,
        status=mem.status,
        provenance_source=mem.provenance_source,
        created_at=mem.created_at.isoformat() if mem.created_at else None,
        updated_at=mem.updated_at.isoformat() if mem.updated_at else None,
    )

@router.delete("/workspaces/{workspace_id}/memories/{memory_id}")
async def delete_workspace_memory(
    workspace_id: str,
    memory_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Delete a memory record."""
    mem = await db.get(WorkspaceMemoryModel, memory_id)
    if not mem or mem.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Memory '{memory_id}' not found.")
    await db.delete(mem)
    await db.commit()
    return {"status": "deleted", "memory_id": memory_id}

CURATED_LIBRARY_PAPERS = [
    {
        "id": "1706.03762",
        "arxiv_id": "1706.03762",
        "title": "Attention Is All You Need",
        "authors": ["Ashish Vaswani", "Noam Shazeer", "Niki Parmar", "Jakob Uszkoreit", "Llion Jones", "Aidan N. Gomez", "Lukasz Kaiser", "Illia Polosukhin"],
        "year": 2017,
        "category": "Transformers & Attention",
        "abstract": "The dominant sequence transduction models are based on complex recurrent or convolutional neural networks in an encoder-decoder configuration. We propose the Transformer, a model architecture eschewing recurrence and instead relying entirely on an attention mechanism to draw global dependencies between input and output.",
        "benchmarks": ["WMT 2014 English-to-German", "WMT 2014 English-to-French"],
        "pdf_url": "https://arxiv.org/pdf/1706.03762.pdf",
    },
    {
        "id": "2312.00752",
        "arxiv_id": "2312.00752",
        "title": "Mamba: Linear-Time Sequence Modeling with Selective State Spaces",
        "authors": ["Albert Gu", "Tri Dao"],
        "year": 2023,
        "category": "State Space Models",
        "abstract": "Foundation models, now powering most of the exciting applications in deep learning, are almost universally based on the Transformer architecture. We introduce Mamba, a selective state space model that achieves linear-time sequence modeling with selective state compression, matching Transformer quality at 5x higher throughput.",
        "benchmarks": ["Pile Pretraining", "Long Range Arena", "Audio Generation"],
        "pdf_url": "https://arxiv.org/pdf/2312.00752.pdf",
    },
    {
        "id": "2501.12948",
        "arxiv_id": "2501.12948",
        "title": "DeepSeek-R1: Incentivizing Reasoning Capability in LLMs via Reinforcement Learning",
        "authors": ["DeepSeek-AI", "Daya Guo", "Dejian Yang", "Haowei Zhang", "Junxiao Song"],
        "year": 2025,
        "category": "LLM Reasoning & RL",
        "abstract": "We introduce DeepSeek-R1-Zero and DeepSeek-R1, models trained via large-scale reinforcement learning without prior supervised fine-tuning as a step to unlock autonomous reasoning, self-verification, and chain-of-thought expansion for complex mathematical and competitive programming problems.",
        "benchmarks": ["AIME 2024", "MATH-500", "Codeforces", "SWE-bench"],
        "pdf_url": "https://arxiv.org/pdf/2501.12948.pdf",
    },
    {
        "id": "2112.10752",
        "arxiv_id": "2112.10752",
        "title": "High-Resolution Image Synthesis with Latent Diffusion Models",
        "authors": ["Robin Rombach", "Andreas Blattmann", "Dominik Lorenz", "Patrick Esser", "Björn Ommer"],
        "year": 2021,
        "category": "Diffusion & Generative AI",
        "abstract": "By decomposing the image formation process into a sequential application of denoising autoencoders, diffusion models achieve state-of-the-art synthesis results on image data. We propose Latent Diffusion Models (LDM) operating in the latent space of powerful pretrained autoencoders, dramatically reducing computational complexity while retaining synthesis fidelity.",
        "benchmarks": ["ImageNet 256x256", "MS-COCO Text-to-Image", "CelebA-HQ"],
        "pdf_url": "https://arxiv.org/pdf/2112.10752.pdf",
    },
    {
        "id": "2001.08361",
        "arxiv_id": "2001.08361",
        "title": "Scaling Laws for Neural Language Models",
        "authors": ["Jared Kaplan", "Sam McCandlish", "Tom Henighan", "Tom B. Brown", "Benjamin Chess", "Rewon Child", "Scott Gray", "Alec Radford", "Jeffrey Wu", "Dario Amodei"],
        "year": 2020,
        "category": "Scaling & Optimization",
        "abstract": "We investigate empirical scaling laws for language model performance with cross-entropy loss. Loss scales as a power-law with model size, dataset size, and compute used for training, spanning more than seven orders of magnitude.",
        "benchmarks": ["WebText Validation Loss", "Parameter Scaling 10M-100B"],
        "pdf_url": "https://arxiv.org/pdf/2001.08361.pdf",
    },
    {
        "id": "2307.08691",
        "arxiv_id": "2307.08691",
        "title": "FlashAttention-2: Faster Attention with Better Parallelism and Work Partitioning",
        "authors": ["Tri Dao"],
        "year": 2023,
        "category": "Efficiency & Hardware",
        "abstract": "FlashAttention is an exact attention algorithm that reduces memory IO between GPU HBM and SRAM. We introduce FlashAttention-2, optimizing work partitioning across thread blocks and warps to achieve 2x speedup over FlashAttention and reaching up to 73% of theoretical peak FLOPs on A100/H100 GPUs.",
        "benchmarks": ["A100 SXM4 80GB", "H100 SXM5 80GB", "Sequence Length 512-64k"],
        "pdf_url": "https://arxiv.org/pdf/2307.08691.pdf",
    },
    {
        "id": "2106.09685",
        "arxiv_id": "2106.09685",
        "title": "LoRA: Low-Rank Adaptation of Large Language Models",
        "authors": ["Edward J. Hu", "Yelong Shen", "Phillip Wallis", "Zeyuan Allen-Zhu", "Yuanzhi Li", "Shean Wang", "Lu Wang", "Weizhu Chen"],
        "year": 2021,
        "category": "Efficiency & Fine-Tuning",
        "abstract": "An important paradigm in NLP is fine-tuning large pre-trained language models. We propose Low-Rank Adaptation (LoRA), which freezes the pre-trained model weights and injects trainable rank decomposition matrices into each layer of the Transformer architecture, greatly reducing trainable parameters with zero inference latency overhead.",
        "benchmarks": ["GLUE Benchmark", "E2E NLG Challenge", "GPT-3 175B Fine-Tuning"],
        "pdf_url": "https://arxiv.org/pdf/2106.09685.pdf",
    },
    {
        "id": "2005.11401",
        "arxiv_id": "2005.11401",
        "title": "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks",
        "authors": ["Patrick Lewis", "Ethan Perez", "Aleksandra Piktus", "Fabio Petroni", "Vladimir Karpukhin", "Naman Goyal", "Heinrich Küttler", "Mike Lewis", "Wen-tau Yih", "Tim Rocktäschel", "Sebastian Riedel", "Douwe Kiela"],
        "year": 2020,
        "category": "RAG & Retrieval",
        "abstract": "Large pre-trained language models have been shown to store factual knowledge in their parameters. We explore general-purpose fine-tuning recipes for Retrieval-Augmented Generation (RAG) models combining pre-trained parametric and non-parametric memory for language generation.",
        "benchmarks": ["Natural Questions", "TriviaQA", "WebQuestions", "FEVER Fact Verification"],
        "pdf_url": "https://arxiv.org/pdf/2005.11401.pdf",
    },
    {
        "id": "2310.01405",
        "arxiv_id": "2310.01405",
        "title": "Towards Monosemanticity: Decomposing Language Models With Dictionary Learning",
        "authors": ["Trenton Bricken", "Adly Templeton", "Joshua Batson", "Brian Chen", "Adam Jermyn", "Tom Conerly", "Nick Turner", "Cem Anil", "Carson Denison", "Amanda Askell", "Robert Lasenby", "Yifan Wu", "Shauna Kravec", "Nicholas Schiefer", "Todd Phillips", "Alex Tamkin", "Michael Tao", "Kevin Roose", "Nelson Elhage", "Tom Brown", "Dario Amodei", "Chris Olah"],
        "year": 2023,
        "category": "Mechanistic Interpretability",
        "abstract": "Neural network representations are notoriously difficult to understand because individual neurons often respond to unrelated concepts (polysemanticity). We apply sparse autoencoders (SAEs) as an unsupervised dictionary learning technique to extract monosemantic features from residual stream activations.",
        "benchmarks": ["Sparse Autoencoder Reconstruction Loss", "Monosemantic Feature Interpretability"],
        "pdf_url": "https://arxiv.org/pdf/2310.01405.pdf",
    },
    {
        "id": "2006.04439",
        "arxiv_id": "2006.04439",
        "title": "Liquid Time-Constant Networks",
        "authors": ["Ramin Hasani", "Mathias Lechner", "Alexander Amini", "Daniela Rus", "Radu Grosu"],
        "year": 2020,
        "category": "Liquid & Dynamic Networks",
        "abstract": "We introduce Liquid Time-Constant (LTC) neural networks, a class of continuous-time recurrent neural networks with varying hidden state dynamics. LTC models exhibit high expressive power and robustness in continuous-time modeling and robotics control benchmarks.",
        "benchmarks": ["Half-Cheetah Autonomous Control", "Medical Time Series Forecasting"],
        "pdf_url": "https://arxiv.org/pdf/2006.04439.pdf",
    },
]


@router.get("/library")
async def get_curated_library(db: AsyncSession = Depends(get_db)):
    """Fetch curated foundation papers and cached research publications for the Create Library explorer."""
    return {
        "status": "success",
        "total": len(CURATED_LIBRARY_PAPERS),
        "papers": CURATED_LIBRARY_PAPERS,
    }


VALID_PAPER_ORIGINS = {"uploaded", "imported", "curated"}


def _clean_opt_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _paper_to_out(paper: LibraryPaperModel) -> "WorkbenchPaperOut":
    links = getattr(paper, "workspace_links", None) or []
    return WorkbenchPaperOut(
        id=paper.id,
        title=paper.title,
        authors=list(paper.authors_json or []),
        year=paper.year,
        doi=paper.doi,
        arxiv_id=paper.arxiv_id,
        abstract=paper.abstract or "",
        url=paper.url,
        pdf_url=paper.pdf_url,
        origin=paper.origin or "imported",
        is_saved=bool(paper.is_saved),
        saved_at=paper.saved_at.isoformat() if paper.saved_at else None,
        total_pages=paper.total_pages or 1,
        file_hash=paper.file_hash,
        file_path=paper.file_path,
        workspace_ids=sorted(link.workspace_id for link in links),
        created_at=paper.created_at.isoformat() if paper.created_at else "",
        updated_at=paper.updated_at.isoformat() if paper.updated_at else "",
    )


class WorkbenchPaperOut(BaseModel):
    id: str
    title: str
    authors: List[str] = Field(default_factory=list)
    year: Optional[int] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: str = ""
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: str
    is_saved: bool
    saved_at: Optional[str] = None
    total_pages: int = 1
    file_hash: Optional[str] = None
    file_path: Optional[str] = None
    workspace_ids: List[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class WorkbenchPaperListOut(BaseModel):
    papers: List[WorkbenchPaperOut]
    total: int
    limit: int
    offset: int


class WorkbenchPaperUpsertIn(BaseModel):
    id: Optional[str] = None
    title: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = Field(default=None, ge=1000, le=3000)
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: Optional[Literal["uploaded", "imported", "curated"]] = None
    is_saved: Optional[bool] = None
    total_pages: Optional[int] = Field(default=None, ge=1)
    file_hash: Optional[str] = None
    file_path: Optional[str] = None
    workspace_id: Optional[str] = None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Paper title cannot be empty.")
        return cleaned


class WorkbenchPaperPatchIn(BaseModel):
    title: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = Field(default=None, ge=1000, le=3000)
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    abstract: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    origin: Optional[Literal["uploaded", "imported", "curated"]] = None
    is_saved: Optional[bool] = None
    total_pages: Optional[int] = Field(default=None, ge=1)

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Paper title cannot be empty.")
        return cleaned


async def _find_existing_paper(
    db: AsyncSession,
    *,
    paper_id: Optional[str],
    doi: Optional[str],
    arxiv_id: Optional[str],
) -> Optional[LibraryPaperModel]:
    if paper_id:
        by_id = (
            await db.execute(
                select(LibraryPaperModel)
                .options(selectinload(LibraryPaperModel.workspace_links))
                .where(LibraryPaperModel.id == paper_id)
            )
        ).scalar_one_or_none()
        if by_id is not None:
            return by_id

    clauses = []
    if doi:
        clauses.append(LibraryPaperModel.doi == doi)
    if arxiv_id:
        clauses.append(LibraryPaperModel.arxiv_id == arxiv_id)
    if not clauses:
        return None

    return (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(or_(*clauses))
            .limit(1)
        )
    ).scalar_one_or_none()


def _merge_paper_metadata(
    paper: LibraryPaperModel,
    req: WorkbenchPaperUpsertIn,
    *,
    doi: Optional[str],
    arxiv_id: Optional[str],
) -> None:
    now = utcnow()
    if req.title and (not (paper.title or "").strip() or paper.title == "Untitled Paper"):
        paper.title = req.title
    if req.authors:
        paper.authors_json = list(req.authors)
    if req.year is not None and paper.year is None:
        paper.year = req.year
    if doi and not paper.doi:
        paper.doi = doi
    if arxiv_id and not paper.arxiv_id:
        paper.arxiv_id = arxiv_id
    if _clean_opt_str(req.abstract) and not (paper.abstract or "").strip():
        paper.abstract = _clean_opt_str(req.abstract) or ""
    if _clean_opt_str(req.url) and not paper.url:
        paper.url = _clean_opt_str(req.url)
    if _clean_opt_str(req.pdf_url) and not paper.pdf_url:
        paper.pdf_url = _clean_opt_str(req.pdf_url)
    if req.total_pages is not None and (paper.total_pages is None or paper.total_pages <= 1):
        paper.total_pages = req.total_pages
    if _clean_opt_str(req.file_hash) and not paper.file_hash:
        paper.file_hash = _clean_opt_str(req.file_hash)
    if _clean_opt_str(req.file_path) and not paper.file_path:
        paper.file_path = _clean_opt_str(req.file_path)
    if req.is_saved is True and not paper.is_saved:
        paper.is_saved = True
        if paper.saved_at is None:
            paper.saved_at = now
    paper.updated_at = now


@router.get("/papers", response_model=WorkbenchPaperListOut)
async def list_workbench_papers(
    origin: Optional[str] = Query(default=None),
    saved: Optional[bool] = Query(default=None),
    workspace_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List workspace-indexed papers with optional origin, saved, workspace_id, and search filters."""
    norm_origin = _clean_opt_str(origin)
    if norm_origin is not None:
        norm_origin = norm_origin.lower()
        if norm_origin not in VALID_PAPER_ORIGINS:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid origin '{origin}'. Expected one of: {', '.join(sorted(VALID_PAPER_ORIGINS))}.",
            )

    norm_ws_id = _clean_opt_str(workspace_id)
    norm_q = _clean_opt_str(q)

    filters = []
    if norm_origin is not None:
        filters.append(LibraryPaperModel.origin == norm_origin)
    if saved is not None:
        filters.append(LibraryPaperModel.is_saved.is_(saved))
    if norm_q is not None:
        pattern = f"%{norm_q}%"
        filters.append(
            or_(
                LibraryPaperModel.title.ilike(pattern),
                LibraryPaperModel.abstract.ilike(pattern),
                LibraryPaperModel.doi.ilike(pattern),
                LibraryPaperModel.arxiv_id.ilike(pattern),
                cast(LibraryPaperModel.authors_json, String).ilike(pattern),
            )
        )

    base_stmt = select(LibraryPaperModel)
    count_stmt = select(func.count(func.distinct(LibraryPaperModel.id)))

    if norm_ws_id is not None:
        base_stmt = base_stmt.join(
            WorkspacePaperModel,
            WorkspacePaperModel.paper_id == LibraryPaperModel.id,
        ).where(WorkspacePaperModel.workspace_id == norm_ws_id)
        count_stmt = count_stmt.join(
            WorkspacePaperModel,
            WorkspacePaperModel.paper_id == LibraryPaperModel.id,
        ).where(WorkspacePaperModel.workspace_id == norm_ws_id)

    if filters:
        base_stmt = base_stmt.where(*filters)
        count_stmt = count_stmt.where(*filters)

    total = (await db.execute(count_stmt)).scalar() or 0
    rows = (
        await db.execute(
            base_stmt.options(selectinload(LibraryPaperModel.workspace_links))
            .order_by(LibraryPaperModel.updated_at.desc(), LibraryPaperModel.id.asc())
            .offset(offset)
            .limit(limit)
        )
    ).scalars().all()

    return WorkbenchPaperListOut(
        papers=[_paper_to_out(p) for p in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.post("/papers", response_model=WorkbenchPaperOut)
async def upsert_workbench_paper(
    req: WorkbenchPaperUpsertIn,
    db: AsyncSession = Depends(get_db),
):
    """Upsert a paper by canonical ID, DOI, or arXiv ID, merging metadata safely."""
    paper_id = _clean_opt_str(req.id)
    doi = _clean_opt_str(req.doi)
    arxiv_id = _clean_opt_str(req.arxiv_id)
    ws_id = _clean_opt_str(req.workspace_id)

    if ws_id is not None:
        ws = await db.get(WorkspaceModel, ws_id)
        if not ws:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Workspace '{ws_id}' not found.",
            )

    paper = await _find_existing_paper(db, paper_id=paper_id, doi=doi, arxiv_id=arxiv_id)

    if paper is not None:
        _merge_paper_metadata(paper, req, doi=doi, arxiv_id=arxiv_id)
        await db.commit()
    else:
        if not req.title:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Paper 'title' is required when creating a new paper.",
            )
        canonical_id = paper_id or (
            f"doi:{doi}" if doi else (f"arxiv:{arxiv_id}" if arxiv_id else f"paper-{uuid.uuid4().hex[:12]}")
        )
        now = utcnow()
        is_saved = bool(req.is_saved) if req.is_saved is not None else False
        paper = LibraryPaperModel(
            id=canonical_id,
            title=req.title,
            authors_json=list(req.authors or []),
            year=req.year,
            doi=doi,
            arxiv_id=arxiv_id,
            abstract=_clean_opt_str(req.abstract) or "",
            url=_clean_opt_str(req.url),
            pdf_url=_clean_opt_str(req.pdf_url),
            origin=req.origin or ("uploaded" if canonical_id.startswith("upload-") else "imported"),
            is_saved=is_saved,
            saved_at=now if is_saved else None,
            total_pages=req.total_pages or 1,
            file_hash=_clean_opt_str(req.file_hash),
            file_path=_clean_opt_str(req.file_path),
            created_at=now,
            updated_at=now,
        )
        db.add(paper)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            paper = await _find_existing_paper(db, paper_id=canonical_id, doi=doi, arxiv_id=arxiv_id)
            if paper is None:
                raise
            _merge_paper_metadata(paper, req, doi=doi, arxiv_id=arxiv_id)
            await db.commit()

    if ws_id is not None:
        existing_link = await db.get(WorkspacePaperModel, (ws_id, paper.id))
        if existing_link is None:
            db.add(WorkspacePaperModel(workspace_id=ws_id, paper_id=paper.id, added_at=utcnow()))
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()

    refreshed = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper.id)
        )
    ).scalar_one()
    return _paper_to_out(refreshed)


@router.patch("/papers/{paper_id}", response_model=WorkbenchPaperOut)
async def patch_workbench_paper(
    paper_id: str,
    req: WorkbenchPaperPatchIn,
    db: AsyncSession = Depends(get_db),
):
    """Update metadata or saved status on an existing paper."""
    paper = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper_id)
        )
    ).scalar_one_or_none()
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' not found.",
        )

    if req.title is not None:
        paper.title = req.title
    if req.authors is not None:
        paper.authors_json = list(req.authors)
    if req.year is not None:
        paper.year = req.year
    if req.doi is not None:
        paper.doi = _clean_opt_str(req.doi)
    if req.arxiv_id is not None:
        paper.arxiv_id = _clean_opt_str(req.arxiv_id)
    if req.abstract is not None:
        paper.abstract = req.abstract
    if req.url is not None:
        paper.url = _clean_opt_str(req.url)
    if req.pdf_url is not None:
        paper.pdf_url = _clean_opt_str(req.pdf_url)
    if req.origin is not None:
        paper.origin = req.origin
    if req.total_pages is not None:
        paper.total_pages = req.total_pages
    if req.is_saved is not None:
        paper.is_saved = req.is_saved
        paper.saved_at = (paper.saved_at or utcnow()) if req.is_saved else None

    paper.updated_at = utcnow()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another paper already uses that DOI or arXiv ID.",
        ) from exc

    refreshed = (
        await db.execute(
            select(LibraryPaperModel)
            .options(selectinload(LibraryPaperModel.workspace_links))
            .where(LibraryPaperModel.id == paper_id)
        )
    ).scalar_one()
    return _paper_to_out(refreshed)


@router.put("/papers/{paper_id}/workspaces/{workspace_id}")
async def add_paper_to_workspace(
    paper_id: str,
    workspace_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Associate a paper with a workspace (idempotent)."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' not found.",
        )
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{workspace_id}' not found.",
        )

    existing = await db.get(WorkspacePaperModel, (workspace_id, paper_id))
    if existing is None:
        db.add(WorkspacePaperModel(workspace_id=workspace_id, paper_id=paper_id, added_at=utcnow()))
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()

    return {"status": "linked", "paper_id": paper_id, "workspace_id": workspace_id}


@router.delete("/papers/{paper_id}/workspaces/{workspace_id}")
async def remove_paper_from_workspace(
    paper_id: str,
    workspace_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Remove a paper's association with a workspace without deleting the global paper."""
    paper = await db.get(LibraryPaperModel, paper_id)
    if not paper:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' not found.",
        )
    ws = await db.get(WorkspaceModel, workspace_id)
    if not ws:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workspace '{workspace_id}' not found.",
        )

    link = await db.get(WorkspacePaperModel, (workspace_id, paper_id))
    if not link:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' is not linked to workspace '{workspace_id}'.",
        )

    await db.delete(link)
    await db.commit()
    return {"status": "unlinked", "paper_id": paper_id, "workspace_id": workspace_id}

