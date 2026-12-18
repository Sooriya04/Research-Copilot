# Navigation Regression Audit (Post-Phase 1 `bb08dac`)

**Investigation Type:** Read-Only Audit  
**Branches / Commits Inspected:** `main` (`bb08dac`), `dev` (`dd9e507`)  
**Files Audited:** `frontend/src/components/layout/Sidebar.jsx`, `frontend/src/components/layout/navConfig.js`, `frontend/src/App.jsx`, `frontend/src/components/modals/CommandPaletteModal.jsx`, `frontend/src/views/OverviewView.jsx`, `frontend/src/views/LiteratureResultsView.jsx`, `frontend/src/views/*`

---

## 1. Executive Summary & Exact Cause of Regression

**None of the existing views, routes, or underlying features were deleted.**  
Every view component and every route in `frontend/src/App.jsx` remains intact and functional.

**Exact Cause:**  
In commit `bb08dac` (`feat(frontend): complete Phase 1 foundation & navigation refactoring`), `frontend/src/components/layout/Sidebar.jsx` replaced the 4-group, 11-item `NAV_GROUPS` array with a flat 5-item `PRIMARY_NAV_ITEMS` list from `frontend/src/components/layout/navConfig.js`:
- **Home** (`/`)
- **Discover** (`/search`)
- **Library** (`/workspaces`)
- **Research Chat** (`/chat`)
- **Research Analysis** (`/novelty`)

Because `Sidebar.jsx` now renders only those 5 flat `<NavLink>` items without collapsible sub-links or secondary tabs inside the target pages (which are not scheduled until Phases 3–5), **7 previously visible sidebar links** (`Discovered Papers`, `Import Papers`, `Feature Matrix` / Paper Comparison, `Knowledge Graph`, `LitGraph`, `Paper Reader`) plus **Benchmarks / Experiment Studio** and **Manuscript** have no visible sidebar entry point.

---

## 2. Features That Remain Functional

All underlying views and API integrations remain completely intact in `frontend/src/views/`:
1. **Literature Search** (`LiteratureSearchView.jsx` at `/search`) — Directly reachable via **Discover** in the sidebar.
2. **Discovered Papers** (`LiteratureResultsView.jsx` at `/search-results`) — Reachable by submitting a search from `/search` or `OverviewView`.
3. **Import Papers** (`CreateView.jsx` at `/create`) — Functional; also augmented by `ImportPaperModal.jsx` (added in Phase 2, `dd9e507`), though `ImportPaperModal` is not yet triggered from `OverviewView` or `WorkspacesView`.
4. **Paper Comparison / Feature Matrix** (`PaperComparisonView.jsx` at `/compare`, `/matrix`, `/paper-comparison`) — Functional; reachable from `OverviewView` quick-action card, `LiteratureResultsView` header button, and `SelectionActionBar` (`Analyze Selected`).
5. **Knowledge Graph** (`KnowledgeGraphView.jsx` at `/knowledge-graph`) — Functional; reachable from `OverviewView` quick-action card, `LiteratureResultsView` header button, `CommandPaletteModal` (`⌘K`), and keyboard shortcut `4`.
6. **Novelty Studio & Research Gaps** (`NoveltyStudioPage.jsx` at `/novelty`, `/novelty-studio`, and `/research-gaps` redirect) — Directly reachable via **Research Analysis** in the sidebar.
7. **LitGraph** (`LitGraphView.jsx` at `/litgraph`) — Functional; reachable via `CommandPaletteModal` (`⌘K`).
8. **Benchmarks & Experiment Studio** (`BenchmarksView.jsx` at `/experiment-studio`) — Functional; reachable via `CommandPaletteModal` (`⌘K`, labeled "Experiment Studio").
9. **Paper Reader** (`PaperReaderView.jsx` at `/pdf-inspector`) — Functional; reachable from `OverviewView`, `LiteratureResultsView`, `PaperDetailModal`, `ChatView` ("Open in Reader"), and `CommandPaletteModal`.
10. **Manuscript** (`ManuscriptView.jsx` at `/manuscript`) — Static "Coming Soon" placeholder view (62 lines, no API calls), unchanged from before `bb08dac`.

---

## 3. Features That Have Become Inaccessible (or Hidden from Primary Navigation)

| Feature | Previous Visible Entry Point | Current Accessibility | Severity |
| :--- | :--- | :--- | :--- |
| **LitGraph** (`/litgraph`) | Sidebar `ANALYSIS → LitGraph` | `⌘K` Command Palette or direct URL only (no link in `Discover` or `Sidebar`) | **High** |
| **Benchmarks & Experiment Studio** (`/experiment-studio`) | Not in old sidebar; was in `⌘K` Command Palette | `⌘K` Command Palette or direct URL only (no link under `Research Analysis`) | **High** |
| **Manuscript** (`/manuscript`) | Direct URL only | Direct URL only (not in `Sidebar`, `CommandPaletteModal`, or `OverviewView`) | **Medium** (placeholder view) |
| **Import Papers** (`/create`) | Sidebar `RESEARCH → Import Papers` | Direct URL only (Phase 2 added `ImportPaperModal`, but Home/Library buttons are Phase 3) | **High** |
| **Knowledge Graph** (`/knowledge-graph`) | Sidebar `ANALYSIS → Knowledge Graph` | Still in `OverviewView`, `LiteratureResultsView`, `⌘K`, shortcut `4`, but missing from `Sidebar` | **Medium** |
| **Feature Matrix / Paper Comparison** (`/compare`) | Sidebar `ANALYSIS → Feature Matrix` | Still in `OverviewView`, `LiteratureResultsView`, `SelectionActionBar`, but missing from `Sidebar` & `⌘K` | **Medium** |
| **Discovered Papers** (`/search-results`) | Sidebar `RESEARCH → Discovered Papers` | Only after running a search (cannot jump back to cached results from `Sidebar`) | **Medium** |
| **Paper Reader** (`/pdf-inspector`) | Sidebar `TOOLS → Paper Reader` | Contextual buttons only (cannot open directly from `Sidebar` to resume last paper) | **Low–Medium** |

---

## 4. Routes Still Registered in `frontend/src/App.jsx`

`bb08dac` and `dd9e507` did **not** remove or alter any route in `frontend/src/App.jsx`. All routes remain registered:
- `/` and `/overview` → `OverviewView`
- `/workspaces` → `WorkspacesView`
- `/create` → `CreateView`
- `/chat` → `ChatView`
- `/search` → `LiteratureSearchView`
- `/search-results` → `LiteratureResultsView`
- `/knowledge-graph` → `KnowledgeGraphView`
- `/compare`, `/matrix`, `/paper-comparison` → `PaperComparisonView`
- `/novelty`, `/novelty-studio` → `NoveltyStudioView`
- `/research-gaps` → `<Navigate to="/novelty?mechanism=gap_realization" replace />`
- `/litgraph` → `LitGraphView`
- `/pdf-inspector` → `PaperReaderView`
- `/experiment-studio` → `BenchmarksView`
- `/manuscript` → `ManuscriptView`
- `/settings` → `SettingsView`
- `*` → `OverviewView`

> **Note:** `/library` and `/analysis` are listed in `navConfig.js` `matchPaths` for future Phase 3/5 routes, and currently fall through to `*` (`OverviewView`) if navigated to directly—which is safe because `Sidebar.jsx` points **Library** to `/workspaces` and **Research Analysis** to `/novelty`.

---

## 5. Components Modified or Removed

- **Removed:** None. Zero views or components were deleted in `bb08dac` or `dd9e507`.
- **Modified in `bb08dac`:**
  - `frontend/src/components/layout/Sidebar.jsx` — Replaced `NAV_GROUPS` (11 items) with `PRIMARY_NAV_ITEMS` (5 items).
  - `frontend/src/components/layout/navConfig.js` *(new)* — Defined the 5 primary items and `matchPaths` for active-state highlighting.
  - `frontend/src/context/AppContext.jsx`, `frontend/src/utils/researchState.js`, `frontend/src/views/ChatView.jsx` — Unrelated to the navigation regression.
- **Unmodified:** `App.jsx`, `TopHeader.jsx`, `CommandPaletteModal.jsx`, `OverviewView.jsx`, and all feature views.

---

## 6. Additional Observations / Regressions Discovered

1. **Keyboard shortcuts `1`–`4` in `App.jsx` (line 40) still map to legacy routes** (`['/', '/workspaces', '/search', '/knowledge-graph']`), which differs from the new 5-item sidebar order (`Home`, `Discover`, `Library`, `Research Chat`, `Research Analysis`).
2. **`navConfig.js` maps `/workspaces` → `Library` and `/novelty` → `Research Analysis`**, but neither `WorkspacesView` nor `NoveltyStudioPage` currently displays sub-navigation tabs to reach sibling views (`CreateView` / `Import` from Library; `PaperComparisonView`, `KnowledgeGraphView`, `BenchmarksView`, `ManuscriptView` from Research Analysis).
3. **`CommandPaletteModal.jsx` is missing entries** for `/compare` (Paper Comparison) and `/manuscript` (Manuscript), and `/experiment-studio` is labeled `Experiment Studio` without mentioning `Benchmarks`.

---

## 7. Recommended Navigation Restoration (Preserving the 5-Item Sidebar)

To keep the **5 primary sidebar destinations** (`Home`, `Discover`, `Library`, `Research Chat`, `Research Analysis` + `Settings`) **and** restore immediate discoverability of every existing feature without waiting for Phases 3–5:

1. **Add expandable / nested sub-items in `Sidebar.jsx` + `navConfig.js`** under the 5 primary destinations (always visible when the parent group is active or toggled, using compact indented sub-links):
   - **Home** (`/`)
   - **Discover** (`/search`)
     - Literature Search (`/search`)
     - Discovered Papers (`/search-results`)
     - LitGraph (`/litgraph`)
   - **Library** (`/workspaces`)
     - Collections / Workspaces (`/workspaces`)
     - Import Papers (`/create`)
     - Paper Reader (`/pdf-inspector`)
   - **Research Chat** (`/chat`)
   - **Research Analysis** (`/novelty`)
     - Novelty & Research Gaps (`/novelty`)
     - Paper Comparison (`/compare`)
     - Knowledge Graph (`/knowledge-graph`)
     - Benchmarks & Experiment Studio (`/experiment-studio`)
     - Manuscript (`/manuscript`)
   - **Footer:** Settings (`/settings`)
2. **Update `CommandPaletteModal.jsx`** to include **Paper Comparison** (`/compare`), **Import Papers** (`/create`), **Benchmarks & Experiment Studio** (`/experiment-studio`), and **Manuscript** (`/manuscript`) so `⌘K` covers 100% of registered routes.
3. **Align `App.jsx` number shortcuts** or document them clearly so they don't surprise users.
