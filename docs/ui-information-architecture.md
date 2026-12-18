# Research-Copilot Information Architecture (Proposed)

**Objective:** Consolidate 11+ fragmented sidebar routes into 5 clear, research-first primary experiences (plus Settings), preserving all existing capabilities through contextual entry points and reusable components.

---

## 1. Primary Navigation

| # | Nav Item | Route | Primary Responsibility | Absorbs / Connects Existing Views |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **Home** | `/` | Research activity overview, recent papers, recent conversations, quick actions (Import, Discover, Start Research) | `OverviewView` |
| 2 | **Discover** | `/search` (results at `/search-results`) | Academic paper search, metadata & PaperRank inspection, save to Library, multi-select for Chat/Analysis | `LiteratureSearchView`, `LiteratureResultsView`, `PaperDetailModal`, `LitGraphView` (contextual) |
| 3 | **Library** | `/library` (with `/workspaces` & `/create` aliased or sub-routed) | Uploaded PDFs, saved/discovered papers, collections (workspaces), single/multi-PDF import, open in Reader | `WorkspacesView`, `CreateView`, `CURATED_LIBRARY` |
| 4 | **Research Chat** | `/chat` | Grounded Q&A with 1 paper, multiple selected papers, or a collection; citation chips linked to Reader pages | `ChatView` + `AskTab` / `CitationChip` / `EvidenceDrawer` patterns |
| 5 | **Research Analysis** | `/analysis` (tabbed shell) | Literature Review, Paper Comparison, Research Gap Analysis, Research Proposal Generation | `PaperComparisonView`, `NoveltyStudioPage`, `KnowledgeGraphView`, `BenchmarksView` (secondary tab) |
| — | **Settings** | `/settings` | Provider keys, models, RAG/retrieval, diagnostics | `SettingsView` (footer nav + `TopHeader` shortcut) |
| — | **Paper Reader** | `/pdf-inspector` | Full-viewport three-zone reading & evidence studio (opened contextually from any paper) | `PaperReaderView` + `PaperReaderSidebar` |

> **Backward Compatibility:** Existing routes (`/workspaces`, `/create`, `/compare`, `/novelty`, `/knowledge-graph`, `/litgraph`, `/experiment-studio`, `/manuscript`, `/pdf-inspector`) remain registered in `App.jsx` so bookmarks, shortcuts, and deep links do not break.

---

## 2. Page Hierarchy & Workspace Context

```
App Shell (Sidebar + TopHeader + Global Modals)
├── Global Workspace / Collection Selector (TopHeader)
├── Home (/)
│   ├── Quick Actions Bar: [Import Papers] [Discover Papers] [Start Research]
│   ├── Recently Accessed Papers (click → Paper Reader or Detail Modal)
│   ├── Recent Conversations (click → Research Chat with thread & context)
│   └── Active Collections Summary
├── Discover (/search, /search-results)
│   ├── Multi-Source Search Bar + Source Filters
│   ├── Results List with Multi-Select Checkboxes
│   ├── Sticky Selection Action Bar: [Save to Collection] [Chat with Selected] [Compare / Analyze]
│   └── PaperDetailModal (Open in Reader | Ask Questions | Save to Library | Add to Analysis)
├── Library (/library)
│   ├── Tabs / Filters: All Papers | Uploaded PDFs | Saved Papers | Collections (Workspaces)
│   ├── Inline Import Dropzone / Modal (Single & Multi-PDF, URL/arXiv/DOI)
│   ├── Multi-Select Action Bar: [Open in Reader] [Chat with Selected] [Run Analysis] [Add to Collection]
│   └── Collection Detail View (papers + workspace memories)
├── Research Chat (/chat)
│   ├── Left/Top Context Rail: Conversation History + Active Grounding Scope (1 Paper / N Papers / Collection)
│   ├── Grounded Message Thread (Markdown + KaTeX + Clickable Page Citations)
│   └── Composer (Attach PDF / Pick from Library / Model Selector / Mode: Auto | Paper | Research)
├── Research Analysis (/analysis)
│   ├── Shared Context Bar: Selected Papers / Active Collection
│   └── Sub-Tabs:
│       ├── Literature Review (synthesis + citations)
│       ├── Paper Comparison (reuses PaperComparisonView)
│       ├── Research Gaps (reuses GapsPanel / extract-gaps)
│       ├── Proposals (reuses NoveltyStudioPage)
│       └── Graph & Benchmarks (contextual links/tabs to KnowledgeGraphView, LitGraphView, BenchmarksView)
└── Paper Reader (/pdf-inspector) — Contextual full-screen workspace
    ├── Unified Header (Back to Library/Discover/Chat, Page/Zoom/Theme controls)
    ├── PDF / HTML Canvas with Coordinate Highlights
    └── PaperReaderSidebar (Ask | Evidence Studio | Synthesis | Benchmarks | Details)
```

---

## 3. Core User Journeys & Cross-View Connections

### Journey A: Importing PDFs (from Home or Library)
1. User clicks **Import Papers** on **Home** or **Library** (no forced new-workspace creation).
2. Reusable `ImportPaperModal` (evolved from `CreateWorkspaceModal`'s `upload` and `import` tabs) accepts:
   - One or multiple PDF files (looping `POST /api/v1/paper/upload` + `POST /api/v1/papers/{id}/ingest` until a batch endpoint is added).
   - arXiv ID / DOI / PDF URL (`POST /api/v1/paper/import-url`).
   - Target Collection (optional; defaults to active workspace or General Library).
3. Imported papers appear immediately in **Library** and **Home → Recently Accessed Papers**, with 1-click **Open in Reader** or **Ask Questions**.

### Journey B: Discover → Paper Detail → Research Chat / Library
1. User searches on **Discover** (`/search` → `/search-results`).
2. Clicking a paper opens `PaperDetailModal` (with PaperRank, reproducibility rubric, GitHub/HF artifacts).
3. From `PaperDetailModal` or the result row, user can:
   - **Save to Library / Collection** (persists to active workspace/library).
   - **Ask Questions** (sets `activeReaderPaper` / chat context and navigates to `/chat`).
   - **Open in Reader** (navigates to `/pdf-inspector`).
4. Checking multiple result rows reveals a sticky selection bar: **Save Selected**, **Chat with Selected**, **Compare / Analyze Selected**.

### Journey C: Collections as Reusable Research Contexts
- Existing **Workspaces** (`/api/v1/workbench/workspaces`) serve as **Collections**—no duplicate backend entity is needed.
- Selecting a Collection in `TopHeader` or **Library** scopes:
  - **Research Chat** (uses collection papers + `workspaceMemories`).
  - **Research Analysis** (pre-populates Comparison, Gaps, and Proposals with the collection's papers).
  - **Home** (filters recent activity or highlights the active collection).

### Journey D: Reading ↔ Chatting ↔ Citation Verification
1. **Chat → Reader:** Clicking a citation chip (e.g., `[p. 4, Section 3.1]`) in **Research Chat** or `AskTab` sets `activeReaderPaper`, passes `{ page, excerpt, highlight_rects }`, and opens `/pdf-inspector` scrolled directly to `#wasm-pdf-page-${page}` with bounding-box highlight via `POST /api/v1/evidence/verify-excerpt`.
2. **Reader → Chat:** Clicking "Open in Full Chat" from `PaperReaderSidebar` preserves the active paper and conversation context into `/chat`.

### Journey E: Selected Papers → Research Analysis
1. User selects 2–5 papers in **Discover** or **Library** and clicks **Analyze Selected**.
2. `selectedAnalysisPapers` (replacing/generalizing `comparisonPapers` in `AppContext`) flows into `/analysis`:
   - **Paper Comparison** consumes them via `POST /api/v1/papers/compare`.
   - **Gap Analysis** consumes them via `POST /api/v1/papers/extract-gaps` / `GET /api/v1/graph/gaps`.
   - **Proposal Generation** consumes them via `POST /api/v1/novelty/synthesize`.
   - **Literature Review** synthesizes `synthesis_summary`, shared methods/datasets, and cross-paper gaps.
