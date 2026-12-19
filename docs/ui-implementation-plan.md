# Research-Copilot UI Implementation Plan

**Approach:** Incremental, low-risk evolution of the existing React + Vite frontend. Preserve all working backend contracts, routes, and the three-zone `PaperReaderView`.

---

## Phase 1: Foundation, Theme Fixes & Shared Selection State (COMPLETED)
**Status:** Completed on 2026-12-18 (verified via `npm test` — 8/8 passing — and `npm run build`).
**Goal:** Fix immediate defects in `ChatView`, unify paper/collection selection in `AppContext`, and prepare the 5-item navigation shell without breaking existing routes.

- **Created `frontend/src/utils/researchState.js` & `frontend/src/components/layout/navConfig.js`:**
  - Pure, unit-tested helpers for chat history persistence (`getChatHistoryKey`, `loadChatHistory`, `saveChatHistory`), shared paper selection (`MAX_SELECTED_PAPERS = 5`, `addPaperToSelection`, `removePaperFromSelection`, `togglePaperInSelection`, `getPaperIdentity`), citation targets (`createCitationTarget`), and primary navigation route matching (`PRIMARY_NAV_ITEMS`, `isNavItemActive`).
- **Modified `frontend/src/context/AppContext.jsx`:**
  - Unified `comparisonPapers` into `selectedPapers` (`addSelectedPaper`, `removeSelectedPaper`, `togglePaperSelection`, `clearSelectedPapers`, `isPaperSelected`) while preserving `comparisonPapers` and `add/remove/clearComparisonPaper` aliases.
  - Added `pendingCitationTarget`, `setPendingCitationTarget`, `navigateToCitation`, and `clearPendingCitationTarget`.
- **Modified `frontend/src/views/ChatView.jsx`:**
  - Fixed dark-mode user bubble contrast (`var(--accent-blue, #2563eb)` with `#ffffff` text).
  - Fixed workspace-switch reload race via `loadedWsKeyRef` and enabled global (`default`) chat history persistence.
- **Modified `frontend/src/components/layout/Sidebar.jsx` & `navConfig.js` (Navigation Restoration):**
  - Streamlined primary navigation to **Home**, **Discover**, **Library**, **Research Chat**, and **Research Analysis** (with **Settings** in the footer) and restored compact collapsible secondary links for **Literature Search**, **Discovered Papers**, **LitGraph**, **Collections / Workspaces**, **Import Papers**, **Paper Reader**, **Novelty & Research Gaps**, **Paper Comparison**, **Knowledge Graph**, **Benchmarks & Experiment Studio**, and **Manuscript**.
  - Updated `CommandPaletteModal.jsx` with live search filtering across all 13 research destinations and updated `App.jsx` keyboard shortcuts `1`–`5` to align with the 5 primary destinations.
- **Added `frontend/tests/phase1.test.mjs`:**
  - Covers chat persistence across workspaces, global chat persistence, dark-mode contrast, paper selection/removal/dedup/max-5 limit, citation navigation state, and 5-item sidebar + legacy route matching.

---

## Phase 2: Contextual Paper Actions & Reusable Import Flow (COMPLETED)
**Status:** Completed on 2026-12-18 (verified via `npm test` — 20/20 passing — and `npm run build`).
**Goal:** Connect `Discover`, `PaperDetailModal`, and `Home`/`Library` imports without forcing workspace creation per paper.

- **Created `frontend/src/utils/paperActions.js`:**
  - `formatFileSize`, `uploadSinglePdf` (`POST /api/v1/paper/upload`), `uploadMultiplePdfs` (bounded concurrency = 2 with per-file progress/error callbacks), and `savePapersToWorkspaceLibrary` (`PATCH /api/v1/workbench/workspaces/{id}` with honest error handling when no workspace is active or API fails).
- **Created `frontend/src/components/modals/ImportPaperModal.jsx` & wired in `AppContext.jsx` / `App.jsx` / `CreateView.jsx`:**
  - Drag-and-drop and multi-file PDF picker, file sizes, pre-upload removal, bounded-concurrency upload progress, individual file error display, per-file and batch **Retry Failed**, and preserved URL/arXiv/DOI import tab (`POST /api/v1/paper/import-url`).
  - Accessible via `openImportModal()` from `CreateView.jsx` without forcing new-workspace creation.
- **Modified `frontend/src/components/modals/PaperDetailModal.jsx`:**
  - Added **Ask Questions** (navigates to `/chat` with paper context), **Save to Library** (persists to active workspace `state_json.saved_papers` and syncs `AppContext` via `updateWorkspaceInState`), and **Add to Analysis** (uses `AppContext` `selectedPapers` with dedup and max-5 enforcement).
- **Created `frontend/src/components/common/SelectionActionBar.jsx` & updated `frontend/src/views/LiteratureResultsView.jsx` & `ChatView.jsx`:**
  - Added per-row selection checkboxes, `Details` modal trigger, limit enforcement, and sticky `SelectionActionBar` (`Chat with Selected`, `Analyze Selected`, `Save to Library`, `Clear Selection`).
  - Added clear single-paper grounding notice in `ChatView.jsx` when multiple papers are selected.
- **Added `frontend/tests/phase2.test.mjs`:**
  - Covers single/multi-PDF upload, bounded concurrency, retry behavior, upload failure handling, workspace library persistence, `PaperDetailModal` actions, `SelectionActionBar`, `CreateView` quick-import trigger, and `ChatView` multi-paper notice.

---

## Phase 3: Library & Home Integration (COMPLETED)
**Status:** Completed on 2026-12-18 (verified via `npm test` — 24/24 passing — and `npm run build`).
**Goal:** Establish a unified **Library** view and upgrade **Home** (`OverviewView`) into a research launchpad.

- **Updated `frontend/src/utils/researchState.js` & `ImportPaperModal.jsx`:**
  - Added `getUploadedPapers`, `recordUploadedPapers` (`rc_uploaded_papers`), and `listRecentConversations` (reading real `rc_chat_history_*` entries without fabricated data).
- **Created `frontend/src/views/LibraryView.jsx` & registered `/library` in `App.jsx`, `TopHeader.jsx`, and `navConfig.js`:**
  - Consolidates **Uploaded Papers** (`rc_uploaded_papers`), **Saved Papers** (SQLite `workspace.state_json.saved_papers` + Curated Foundation Library from `GET /api/v1/workbench/library`), and **Collections** (`GET /api/v1/workbench/workspaces`).
  - Reuses `ImportPaperModal`, `PaperDetailModal`, `SelectionActionBar`, and `AppContext` `selectedPapers`.
- **Modified `frontend/src/views/OverviewView.jsx` (Home):**
  - Added **Quick Actions** (`Import Papers`, `Discover Papers`, `Start Research`, `Open Library`), **Recently Accessed Papers** (with Reader & Details actions), **Recent Conversations** (derived from persisted chat histories), and **Workspaces**.
- **Added `frontend/tests/phase3.test.mjs`:**
  - Covers uploaded paper tracking, recent conversation derivation, `OverviewView` sections, `LibraryView` sections/actions, and `/library` + legacy route compatibility.

---

## Phase 4: Research Chat Redesign & Citation Linking (COMPLETED)
**Status:** Completed on 2026-12-19 (verified via `npm test` — 27/27 passing — and `npm run build`).
**Goal:** Transform `ChatView.jsx` from a generic single-thread chatbot into a grounded multi-context research workspace.

- **Modified `frontend/src/utils/researchState.js`:**
  - Added `normalizeChatCitations(citations, paper)` to map real backend citations into `CitationChip` / `EvidenceInspectionPanel` / `EvidenceDrawer` format without fabricating citations.
- **Modified `frontend/src/views/ChatView.jsx`:**
  - Replaced the oversized welcome bubble with a compact context bar supporting **Single Paper**, **Selected Papers** (with promote-primary, remove chip, and honest multi-paper RAG limitation notice), and **Workspace / Collection** switching.
  - Reused `CitationChip`, `WebCitationChip`, `EvidenceInspectionPanel`, and `EvidenceDrawer` from `EvidenceDrawer.jsx`, wired to `navigateToCitation`.
  - Integrated provider/model selection (`GET /api/v1/settings/providers` + `ModelConfigModal`), research mode selector (`Auto` / `Paper` / `Research`), SSE streaming via `POST /api/v1/chat/stream` with fallback to `POST /api/v1/chat/message`, and 5 suggested academic actions.
  - Preserved `loadedWsKeyRef` workspace-switch and global chat persistence guards.
- **Modified `frontend/src/views/PaperReaderView.jsx`:**
  - Consumes `pendingCitationTarget` via `handleHighlightEvidence` and clears it after jumping/highlighting.
- **Added `frontend/tests/phase4.test.mjs`:**
  - Covers citation normalization, context modes, limitation notice, streaming/provider integration, persistence guards, and `PaperReaderView` citation target consumption.

---

## Phase 5: Research Analysis Hub (COMPLETED)
**Status:** Completed on 2026-12-19 (verified via `npm test` — 30/30 passing — and `npm run build`).
**Goal:** Unify Literature Review, Paper Comparison, Gap Analysis, Knowledge Graph, Benchmarks & Experiment Studio, and Manuscript under `/novelty` and `/analysis` without duplicating existing modules.

- **Created `frontend/src/views/ResearchAnalysisView.jsx`:**
  - Compact shared **Selected Paper Context Bar** consuming `AppContext` `selectedPapers` (max 5), with details modal trigger, Paper Reader jump, remove/clear actions, and empty-state links to **Discover** (`/search`) and **Library** (`/library`).
  - Lazy-loaded module tabs synced with `?tab=...` query params and an `Open Standalone` shortcut to each legacy route:
    1. **Research Gaps & Novelty** (`NoveltyStudioView`)
    2. **Paper Comparison** (`PaperComparisonView`)
    3. **Knowledge Graph** (`KnowledgeGraphView`)
    4. **Benchmarks & Experiment Studio** (`BenchmarksView`)
    5. **Manuscript** (`ManuscriptView`, explicitly badged `Placeholder` — UI is currently "Coming Soon" though `POST /api/v1/manuscript/draft` exists on the backend)
- **Modified `frontend/src/App.jsx`, `TopHeader.jsx`, and `SelectionActionBar.jsx`:**
  - Registered `ResearchAnalysisView` at `/novelty` and `/analysis` while keeping `/novelty-studio`, `/compare`, `/matrix`, `/paper-comparison`, `/knowledge-graph`, `/experiment-studio`, and `/manuscript` intact.
  - Updated `SelectionActionBar` `Analyze Selected` to open `/novelty?tab=compare`.
- **Added `frontend/tests/phase5.test.mjs`:**
  - Covers hub module reuse, shared paper context, Manuscript placeholder status, and legacy route preservation.

---

## Phase 6: Optional Backend Enhancements (Recommended Follow-ups)
These are not blockers for Phases 1–3, but are required for full parity in Phases 4–5:
1. **Multi-paper / collection RAG endpoint:** Extend `POST /api/v1/chat/message` (or add `POST /api/v1/papers/chat-multi`) to accept `paper_ids: List[str]` and `workspace_id` for true multi-document chunk retrieval.
2. **Library persistence endpoint:** Add lightweight CRUD (`/api/v1/library/papers`) or formalize `WorkspaceModel.state_json.papers` so uploaded PDFs and saved papers survive `localStorage` pruning.
3. **Batch PDF upload:** Add `POST /api/v1/paper/upload-batch` to ingest multiple PDFs in one request.
4. **Conversation threads persistence:** Persist chat threads in SQLite (`SessionModel` or a `ChatThreadModel`) so **Home → Recent Conversations** works across devices/browsers.
