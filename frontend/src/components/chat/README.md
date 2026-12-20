# Research Chat UI

Minimal, chat-first Research Chat interface built on React 18, CSS custom properties (`styles.css`), `lucide-react`, `marked`, `katex`, and `dompurify`.

## Component Tree

```text
ChatView (views/ChatView.jsx)
├── ChatSidebar (components/chat/ChatSidebar.jsx)
│   └── Date-grouped threads (Today / Yesterday / Previous 7 days / Older), "..." menu (Rename, Delete confirm)
├── ChatHeader (components/chat/ChatHeader.jsx)
│   ├── Sidebar toggle + "Research Chat" title
│   ├── ContextChip (components/chat/ContextChip.jsx) — "This paper" / "Selected papers" (max 5) / "Whole library" + Workspace switcher
│   └── Paper Reader toggle (BookOpen)
├── ChatMessageList (components/chat/ChatMessageList.jsx)
│   ├── EmptyState (components/chat/EmptyState.jsx) — scope-adaptive 2×2 prompt cards
│   ├── ChatMessage (components/chat/ChatMessage.jsx, React.memo)
│   │   ├── MarkdownRenderer (common/MarkdownRenderer.jsx) — GFM + KaTeX + inline [p.X] / [Web: domain] citation chips
│   │   ├── Status line / pulsing dots, mode tag, inline error card, "Stopped" tag
│   │   └── Hover action row (Copy, Regenerate, Thumbs Up/Down, "N sources" expandable list)
│   └── Floating "Scroll to latest" button
├── ChatComposer (components/chat/ChatComposer.jsx)
│   ├── Auto-growing textarea (1–8 lines, IME-safe Enter/Shift+Enter)
│   ├── "+" menu ("Upload PDF", "Add paper from library")
│   ├── Mode pill dropdown (Auto / Paper / Research)
│   ├── Model pill -> ModelPickerPopover (components/chat/ModelPickerPopover.jsx)
│   └── Circular Send / Stop button
├── LibraryPaperPickerModal (components/chat/LibraryPaperPickerModal.jsx)
├── EvidenceInspectionPanel (components/reader/EvidenceDrawer.jsx)
└── ModelConfigModal (components/modals/ModelConfigModal.jsx)
```

## Stream Adapter Contract (`components/chat/streamClient.js`)

`consumeSseStream(body, onEvent, signal)` normalizes SSE events into 5 canonical types (ignoring unknown events and tolerating missing fields):

- `status`: `{ stage, message }`
- `sources`: `{ citations, web_sources, mode_used, router_reason }`
- `delta`: `{ content }`
- `error`: `{ code, message, provider, retryable }`
- `done`: `{ status, message_id, usage, model, provider }`

Set `VITE_CHAT_MOCK=1` to run `runMockStream()` and exercise the full `status -> sources -> delta* -> done` (and `mock error bad_key` / `mock error rate_limited`) flow without backend changes.

## Backend Endpoints

- **Required (live):**
  - `GET /api/v1/chat/threads`, `POST /api/v1/chat/threads`, `PATCH /api/v1/chat/threads/{id}`, `DELETE /api/v1/chat/threads/{id}`, `GET /api/v1/chat/threads/{id}/messages`, `POST /api/v1/chat/threads/import`
  - `POST /api/v1/chat/stream` (emits `delta`, `done`)
  - `POST /api/v1/chat/message` (single-paper RAG + citations + web sources)
  - `GET /api/v1/settings/providers`, `GET /api/v1/library/papers`, `POST /api/v1/paper/upload`
- **Optional (feature-detected, graceful fallback):**
  - `GET /api/v1/settings/providers/{id}/models` (falls back to single model from `/api/v1/settings/providers`; 5-minute memory cache)
  - `POST /api/v1/chat/threads/{id}/regenerate` (falls back to client-side replace + resend)
  - `POST /api/v1/chat/messages/{id}/feedback` (falls back to `localStorage` persistence)
