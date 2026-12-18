# Research-Copilot Frontend & UX Architecture Audit

**Audit Scope:** Read-only architectural, UX, and backend-integration audit of `/media/workspace/Research-Copilot/frontend/src/` and `/media/workspace/Research-Copilot/src/api/`.  
**Goal:** Establish a factual baseline for evolving Research-Copilot from a fragmented, chat-and-tool-centric interface into a cohesive, research-first application without rebuilding the frontend or duplicating existing capabilities.

---

## 1. Existing Frontend Architecture

### 1.1 Tech Stack & Build Setup
- **Framework:** React 18 (`react@^18.3.1`, `react-dom@^18.3.1`) with Vite (`vite@^5.2.11`), configured in `frontend/package.json`.
- **Routing:** `react-router-dom@^6.23.1` (`BrowserRouter` in `frontend/src/main.jsx`, `Routes` in `frontend/src/App.jsx`).
- **Styling:** Single global stylesheet `frontend/src/styles/styles.css` (6,446 lines) plus inline `style={{...}}` overrides across views.
- **Icons & Rendering:** `lucide-react` (`^1.45.0`), `marked` + `dompurify` (`MarkdownRenderer.jsx`), `katex` (`MathRenderer.jsx`).
- **Graphs & PDF:** `vis-network` (`KnowledgeGraphView.jsx`), `react-force-graph-2d` + `d3` (`LitGraphView.jsx`), client-side PDF-to-HTML/image rendering via `frontend/src/utils/pdfWasmConverter.js` and `frontend/src/utils/paperPageCache.js`.

### 1.2 Application Shell & Layout (`frontend/src/App.jsx`)
- **Shell:** `.app-layout` flex container (`Sidebar` + `.main-content` containing `TopHeader` + `.content-body`).
- **Reader Exception:** When `location.pathname === '/pdf-inspector'`, `TopHeader` is hidden and `.content-body` receives `.reader-body` so `PaperReaderView` occupies the full viewport.
- **Global Overlays:** `CommandPaletteModal`, `PaperDetailModal`, and `CreateWorkspaceModal` are mounted at the root in `App.jsx` (lines 86–88).
- **Global Keyboard Shortcuts (`App.jsx` lines 33–45 & `AppContext.jsx` lines 652–665):**
  - `1`–`4` navigate to `/`, `/workspaces`, `/search`, `/knowledge-graph`.
  - `Cmd/Ctrl + K` toggles `CommandPaletteModal`; `Esc` closes `CommandPaletteModal` and `PaperDetailModal`.

### 1.3 Routing Structure (`frontend/src/App.jsx` lines 60–81)
All views are `React.lazy` loaded inside `<Suspense>`:
- `/` and `/overview` → `OverviewView`
- `/workspaces` → `WorkspacesView`
- `/create` → `CreateView`
- `/chat` → `ChatView`
- `/search` → `LiteratureSearchView`
- `/search-results` → `LiteratureResultsView`
- `/knowledge-graph` → `KnowledgeGraphView`
- `/compare`, `/matrix`, `/paper-comparison` → `PaperComparisonView`
- `/novelty`, `/novelty-studio` → `NoveltyStudioView` (re-exports `views/novelty/NoveltyStudioPage.jsx`)
- `/research-gaps` → `<Navigate to="/novelty?mechanism=gap_realization" replace />`
- `/litgraph` → `LitGraphView`
- `/pdf-inspector` → `PaperReaderView`
- `/experiment-studio` → `BenchmarksView`
- `/manuscript` → `ManuscriptView` (static "Coming Soon" placeholder)
- `/settings` → `SettingsView`
- `*` → `OverviewView`

### 1.4 Navigation (`frontend/src/components/layout/Sidebar.jsx` & `TopHeader.jsx`)
`Sidebar.jsx` currently exposes **11 primary items** across 4 groups (`WORKSPACE`, `RESEARCH`, `ANALYSIS`, `TOOLS`) plus `Settings` in the footer:
1. `WORKSPACE`: Overview (`/`), Workspaces (`/workspaces`)
2. `RESEARCH`: Literature Search (`/search`), Discovered Papers (`/search-results`), Import Papers (`/create`)
3. `ANALYSIS`: Feature Matrix (`/compare`), Knowledge Graph (`/knowledge-graph`), Novelty & Gaps (`/novelty`), LitGraph (`/litgraph`)
4. `TOOLS`: Paper Reader (`/pdf-inspector`), Research Chat (`/chat`)
5. Footer: Settings (`/settings`) + SQLite/API health indicator.

`TopHeader.jsx` provides:
- Left: Active Workspace selector pill (opens `CreateWorkspaceModal`) + clear (`X`) button + current view breadcrumb.
- Center: `⌘K` search trigger (`openCmdPalette`).
- Right: Theme toggle (`light` / `dark`) + Settings icon button.

### 1.5 State Management (`frontend/src/context/AppContext.jsx`)
- Single React Context (`AppProvider`, 856 lines) backed by `localStorage` with workspace-scoped keys (`rc_ws_${wsId}_*` or `rc_*` when global).
- **Key state:**
  - `theme` (defaults to `'light'` if `rc_theme` is unset), `sessionId`, `systemConnected` (polls `GET /api/v1/health` every 30s).
  - `workspaces`, `activeWorkspace`, `workspaceMemories`.
  - `searchQuery`, `searchResults` (capped at 30 in `localStorage` via `compactPaperForStorage`), `sourceCounts`, `selectedSources`.
  - `selectedPaper` (for `PaperDetailModal`), `activeReaderPaper`, `comparisonPapers` (max 5).
  - `addedToGraphPaperIds`, `litGraphData`, `litGraphTarget`.
- **Proactive quota guard:** `safeStorageSet` (lines 28–55) and mount cleanup (lines 205–225) prune `_search_results`, `_reader_paper`, and `_litgraph_data` keys if `localStorage` exceeds ~2 MB.

### 1.6 Design System & Responsive Behavior (`frontend/src/styles/styles.css`)
- **Design Tokens (lines 10–100):**
  - `:root` defines light mode; `body.dark-theme` defines dark zinc palette (`--bg-canvas: #09090b`, `--bg-card: #18181b`, `--bg-subtle: #27272a`, `--border-subtle: #27272a`, `--text-primary: #fafafa`, `--text-secondary: #a1a1aa`, `--text-muted: #71717a`, `--accent-primary: #fafafa`, `--accent-blue: #3b82f6`, `--accent-emerald: #10b981`, `--accent-amber: #f59e0b`, `--accent-rose: #f43f5e`, `--accent-violet: #8b5cf6`).
  - Typography: `--font-main` (`Plus Jakarta Sans`) and `--font-code` (`JetBrains Mono`).
- **Responsive Breakpoints:**
  - `max-width: 1024px`: collapses `#reader-grid-container` to `1fr`.
  - `max-width: 900px`: stacks `.cfg-root` and `.cfg-providers-layout` in `SettingsView`.
  - `max-width: 768px`: converts `.sidebar` to an off-canvas drawer (`.sidebar.mobile-open` + `.sidebar-backdrop`), hides `.header-center`, and stacks `.nov-stage-rail` / `.nov-advanced-grid`.

---

## 2. Existing Pages & Responsibilities

| View | File | Responsibility | Backend Endpoints Used |
| :--- | :--- | :--- | :--- |
| **Overview** | `OverviewView.jsx` | Quick search, 3 stats, recent papers (from `activeReaderPaper` + `searchResults`), workspace list, 4 quick-action cards | `GET /api/v1/graph/summary`, `POST /api/v1/search/unified` (via `performSearch`) |
| **Workspaces** | `WorkspacesView.jsx` | Workspace CRUD table, search/filter/sort, template creation, archive toggle | `GET/POST /api/v1/workbench/workspaces`, `PATCH/DELETE /api/v1/workbench/workspaces/{id}` |
| **Import Papers** | `CreateView.jsx` | Single PDF upload, arXiv/URL import, 9-paper `CURATED_LIBRARY` launcher (creates a workspace per import and opens Reader) | `POST /api/v1/paper/upload`, `POST /api/v1/paper/import-url`, `POST /api/v1/workbench/workspaces` |
| **Literature Search** | `LiteratureSearchView.jsx` | Multi-source query builder (8 sources, limit 5–25) | `POST /api/v1/search/unified` |
| **Discovered Papers** | `LiteratureResultsView.jsx` | Filterable/sortable search results list, Read, BibTeX, Save to Workspace `localStorage`, Graph toggle, Compare | `POST /api/v1/graph/ingest-paper`, `POST /api/v1/graph/remove-paper` |
| **Paper Reader** | `PaperReaderView.jsx` | Three-zone PDF/HTML reader, coordinate highlights, in-doc search, reading themes, 5-tab `PaperReaderSidebar` | `/api/v1/paper/{id}`, `/api/v1/pdf/proxy`, `/api/v1/pdf/preprint`, `/api/v1/papers/{id}/ingest`, `/api/v1/evidence/*`, `/api/v1/chat/message`, `/api/v1/papers/critique` |
| **Research Chat** | `ChatView.jsx` | Full-screen single-thread chat per workspace with optional single-paper grounding and inline PDF upload | `POST /api/v1/chat/message`, `POST /api/v1/paper/upload` |
| **Feature Matrix** | `PaperComparisonView.jsx` | 8-attribute side-by-side comparison matrix for up to 5 papers | `GET /api/v1/paper/{q}`, `GET /api/v1/search/openalex` |
| **Novelty & Gaps** | `views/novelty/NoveltyStudioPage.jsx` | Multi-stage gap extraction & research proposal synthesis + custom proposal builder | `/api/v1/novelty/*`, `/api/v1/graph/gaps` |
| **Knowledge Graph** | `KnowledgeGraphView.jsx` | `vis-network` graph + embedded comparison matrix + gap extraction | `/api/v1/graph/*`, `/api/v1/papers/compare`, `/api/v1/papers/extract-gaps` |
| **LitGraph** | `LitGraphView.jsx` | `react-force-graph-2d` bibliometric citation network | `/api/v1/litgraph/search`, `/api/v1/litgraph/graph/{id}`, `/api/v1/litgraph/query` |
| **Benchmarks** | `BenchmarksView.jsx` | Leaderboards, experiment planner, GitHub code auditor, saved plans | `/api/v1/benchmarks/*` |
| **Manuscript** | `ManuscriptView.jsx` | Static "Coming Soon" placeholder (no API calls) | None |
| **Settings** | `SettingsView.jsx` | 8-section configuration suite (providers, academic keys, RAG, retrieval, agents, infra, security, diagnostics) | `/api/v1/settings/*`, `/api/v1/health` |

---

## 3. Current UI & UX Problems

### 3.1 Research Chat (`frontend/src/views/ChatView.jsx`) Audit
1. **Dark-mode contrast bug on user bubbles (line 420):** `background: isUser ? 'var(--accent-primary, #6366f1)' : ...` with `color: isUser ? '#ffffff' : ...`. In `body.dark-theme`, `--accent-primary` is `#fafafa` (near-white), rendering white text on a white bubble.
2. **Stale thread on workspace switch (lines 61–88 & 109–113):** `messages` is only read from `localStorage` in `useState` initialization. Switching `activeWorkspace` does not reload `messages`, and the persistence `useEffect` immediately overwrites the new workspace's `rc_chat_history_${wsId}` with the old workspace's thread.
3. **Global (`null` workspace) chat is never persisted (line 110):** `if (activeWorkspace?.id)` skips saving when no workspace is active, even though line 64 reads `rc_chat_history_default`.
4. **Excessive empty space & chat-first framing:** On initial load, a single welcome bubble sits at the top of a `flex: 1` full-viewport card (`height: calc(100vh - 70px)`), leaving most of the screen blank while presenting generic assistant bullet points instead of active research context.
5. **Unclear distinction between paper context, workspace context, and conversation context:** Workspace title, memories badge, and `activeReaderPaper` are packed into a single subtitle line (`lines 312–322`). There is no way to detach `activeReaderPaper`, attach multiple papers, or select a collection/workspace as a scoped RAG context.
6. **Missing citation & evidence visualization:** `ChatView.jsx` saves `paper_referenced: data.paper_referenced` (line 158) but never renders it, and omits `citations`, `web_sources`, `CitationChip`, `WebCitationChip`, and `EvidenceDrawer` that already exist in `PaperReaderSidebar.jsx`.
7. **Missing provider/model selector:** Unlike `AskTab` in `PaperReaderSidebar.jsx`, `ChatView.jsx` does not fetch `/api/v1/settings/providers` or pass `provider`/`model` in `chatPayload`.

### 3.2 Navigation & Workflow Fragmentation
1. **Overcrowded flat sidebar (11 items + Settings):** Discovery is split across `/search` and `/search-results`; imports live in `/create` (which forces creating a brand-new workspace per upload/import); analysis is split across `/compare`, `/knowledge-graph`, `/novelty`, and `/litgraph`.
2. **No unified Library:** Curated papers live in `CreateView.jsx` (`CURATED_LIBRARY`), saved/discovered papers live in `localStorage` (`rc_ws_${id}_search_results`), and uploaded PDFs are transient (`POST /api/v1/paper/upload` returns JSON without persisting to a library table).
3. **Disconnected entry points:**
   - `PaperDetailModal.jsx` only has `Source Document` and `Open in Paper Reader` — no `Ask Questions`, `Save to Library`, or `Add to Comparison`.
   - `OverviewView.jsx` has no direct PDF upload dropzone or recent conversations list.
   - Multi-paper selection only exists implicitly via `addComparisonPaper` (capped at 5) in `LiteratureResultsView.jsx`.
4. **Heavyweight monolithic views:** `KnowledgeGraphView.jsx` (3,507 lines) duplicates comparison matrix and gap extraction logic that also lives in `PaperComparisonView.jsx` and `NoveltyStudioPage.jsx`.

---

## 4. Reusable Components & Functionality (Preserve & Reuse)

| Component / Hook | Location | What Works & Should Be Reused |
| :--- | :--- | :--- |
| **Three-Zone Paper Reader** | `PaperReaderView.jsx`, `PaperReaderSidebar.jsx` | Unified 50px header, `.reader-canvas` with `clean`/`sepia`/`dark` themes, `.wasm-pdf-page` + `.pdf-coordinate-highlight-box` overlays, resizable right sidebar. Preserve intact. |
| **Grounded Citation & Evidence UI** | `PaperReaderSidebar.jsx`, `EvidenceDrawer.jsx`, `EvidenceStudioTab.jsx`, `components/reader/evidence/*` | `CitationChip`, `WebCitationChip`, `EvidenceInspectionPanel`, `EvidenceDrawer`, `ClaimsLedger`, `GroundedQAPanel`, `ReproductionMapCard` — already wired to `/api/v1/evidence/*` and `/api/v1/chat/message`. |
| **Paper Synthesis & Critique** | `PaperSynthesisTab.jsx` | Strengths/limitations, rubric score, claim review wired to `/api/v1/papers/critique` and `/api/v1/papers/claims/review`. |
| **Novelty & Gap Studio** | `views/novelty/*` (`useNoveltyWorkspace.js`, `GapsPanel.jsx`, `ProposalCard.jsx`, `ProposalDetailDrawer.jsx`) | Modularized hook + panel architecture for gap analysis and proposal synthesis. |
| **Paper Detail Modal** | `components/modals/PaperDetailModal.jsx` | PaperRank 6-factor breakdown, reproducibility rubric, GitHub/HF/PWC artifacts fetch (`/api/v1/paper/artifacts/{id}`). Extend footer actions instead of replacing. |
| **Markdown & Math Renderers** | `MarkdownRenderer.jsx`, `MathRenderer.jsx` | Sanitized `marked` + `DOMPurify` + `KaTeX` rendering with code copy and image zoom. |
| **PDF & Page Cache Utils** | `utils/pdfWasmConverter.js`, `utils/paperPageCache.js` | Client-side PDF page rendering and Redis/local caching. |
| **Provider Configurator** | `components/modals/ModelConfigModal.jsx` | Reusable provider/model selector and API key tester. |

---

## 5. Backend Integration Status Summary

### Implemented & Ready to Wire
- **Unified Search:** `POST /api/v1/search/unified` + per-source `/api/v1/search/{source}`.
- **Paper Resolution, Upload & Artifacts:** `GET /api/v1/paper/{id}`, `POST /api/v1/paper/upload` (single PDF, 50 MB), `POST /api/v1/paper/import-url`, `GET /api/v1/paper/artifacts/{id}`.
- **Workspaces & Memories (Collections proxy):** Full CRUD `/api/v1/workbench/workspaces*` and `/memories*`, plus `GET /api/v1/workbench/library` (10 curated papers).
- **Single-Paper RAG & Grounded QA:** `POST /api/v1/papers/{id}/ingest`, `/chat`, `/research`; `POST /api/v1/evidence/ingest`, `POST /api/v1/evidence/verify-excerpt`, `POST /api/v1/evidence/{id}/qa`.
- **Chat & Streaming:** `POST /api/v1/chat/message` (supports `paper_id` RAG or workspace-context LLM completion) and `POST /api/v1/chat/stream` (SSE).
- **Analysis:** `POST /api/v1/papers/compare`, `POST /api/v1/papers/extract-gaps`, `POST /api/v1/papers/critique`, `POST /api/v1/novelty/synthesize`, `POST /api/v1/hypothesis/generate`, `POST /api/v1/manuscript/draft`.

### Backend Gaps (Not Yet Implemented)
1. **No multi-PDF batch upload endpoint:** `POST /api/v1/paper/upload` accepts one `file: UploadFile` at a time and returns transient JSON without persisting to a user library table.
2. **No user-saved Library / Collections CRUD:** No `/api/v1/library` resource exists; workspaces (`WorkspaceModel.state_json`) currently act as the only persistent grouping unit.
3. **No multi-paper or collection-wide RAG chat endpoint:** `POST /api/v1/chat/message` and `/api/v1/papers/{paper_id}/chat` only accept a single `paper_id` (no `paper_ids: List[str]` or `collection_id` multi-document retrieval).
4. **No DB-backed conversation threads list:** Chat history is currently stored only in browser `localStorage` (`rc_chat_history_${wsId}`), not in `SessionModel` or a dedicated chat-thread endpoint.
5. **No dedicated Literature Review endpoint:** `POST /api/v1/papers/compare` provides cross-paper matrix + gaps + `synthesis_summary`, and `POST /api/v1/manuscript/draft` generates a template LaTeX draft, but there is no dedicated multi-paper narrative literature-review synthesis endpoint.
