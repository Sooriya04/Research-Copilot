# Phase 6 — Integration Audit

**Branch:** `dev`  
**Starting HEAD:** `b517499`  
**Scope:** End-to-end integration audit of Phases 1–5 (state, persistence, API contracts, navigation, citation handoff, and reliability).

---

## Confirmed Defects & Fixes

### D1 — High: Orphaned chat histories on workspace deletion
- **Affected Files:** `frontend/src/context/AppContext.jsx` (`deleteWorkspace`)
- **Reproduction:** Create a workspace, send messages in Research Chat, then delete the workspace.
- **Actual Impact:** `rc_ws_${wsId}_*` keys were removed, but `rc_chat_threads_${wsId}` and `rc_chat_history_${wsId}` remained orphaned in `localStorage`.
- **Fix Applied:** Remove `rc_chat_threads_${wsId}` and `rc_chat_history_${wsId}` inside `deleteWorkspace`.

### D2 — High: Nested state setter inside React state updater
- **Affected Files:** `frontend/src/views/ChatView.jsx` (`handleDeleteThread`)
- **Reproduction:** Delete the active or final chat thread in `ChatView`.
- **Actual Impact:** `setActiveThreadId(...)` was called inside the `setThreads((prev) => ...)` updater callback, violating React purity rules and risking double-invocation/stale IDs in StrictMode.
- **Fix Applied:** Compute `remaining` and next `activeThreadId` outside `setThreads` before updating both states.

### D3 — Medium: Uncompacted paper payloads written to `localStorage`
- **Affected Files:** `frontend/src/utils/paperActions.js` (`savePapersToWorkspaceLibrary`)
- **Reproduction:** Save uploaded PDFs (which may include full `markdown` blobs) into an active workspace.
- **Actual Impact:** Uncompacted objects were appended without cap to `rc_ws_${wsId}_search_results`, bypassing `AppContext.jsx`'s 30-item compacted storage policy and risking `localStorage` quota exhaustion.
- **Fix Applied:** Compact saved cache entries (bounded `authors`, 300-char `abstract`, no `markdown`) and cap the synced list at 30 items.

### D4 — Low–Medium: Premature `pendingCitationTarget` consumption on stale reader pages
- **Affected Files:** `frontend/src/views/PaperReaderView.jsx`
- **Reproduction:** Have Paper A open in Reader, navigate to Chat, and click a citation targeting Paper B.
- **Actual Impact:** `useEffect` fired as soon as `convertedPages.length > 0` without checking whether `currentDoc` matched `pendingCitationTarget.paperId`, potentially highlighting the previous paper before Paper B loaded.
- **Fix Applied:** Guard consumption until `currentDoc` matches `pendingCitationTarget.paperId` (when both are present).

---

## Verified Backend / Persistence Limitations (No Fake Implementations)

1. **No genuine multi-paper RAG endpoint:** `POST /api/v1/chat/message` and `/api/v1/papers/{paper_id}/chat` accept only a single `paper_id`. UI preserves `selectedPapers` and explicitly surfaces the limitation.
2. **No independent user Library/Collections CRUD backend:** `Save to Library` persists to `PATCH /api/v1/workbench/workspaces/{id}` (`state_json.saved_papers`); uploaded PDF metadata is tracked in browser `rc_uploaded_papers`.
3. **No batch PDF upload endpoint:** `uploadMultiplePdfs` sends individual `POST /api/v1/paper/upload` requests with bounded concurrency (`2`).
4. **No DB-backed chat-thread persistence:** Threads are stored in `localStorage` (`rc_chat_threads_*`, mirrored to `rc_chat_history_*`).
5. **No dedicated literature-review endpoint:** Synthesis relies on `/api/v1/papers/compare` and `/api/v1/manuscript/draft` (backend exists; `ManuscriptView.jsx` remains a `Coming Soon` placeholder).

---

## Remaining Risks

- **No automated headless browser E2E runner configured** in `frontend/package.json` (`node --test` unit/integration/contract tests only; Playwright/Cypress not installed).
- **`localStorage` quota ceiling (~5 MB):** Mitigated by compaction in `AppContext.jsx` and `paperActions.js`, but long-lived browser sessions with many threads could still approach limits until DB-backed persistence is added.
