export const MAX_SELECTED_PAPERS = 5;

/**
 * Resolve the localStorage key for chat history, including global ('default') workspace.
 */
export function getChatHistoryKey(workspaceId) {
  return `rc_chat_history_${workspaceId || 'default'}`;
}

/**
 * Load persisted chat messages for a workspace (or global 'default').
 * Falls back to `fallbackFactory()` when missing, empty, or malformed.
 */
export function loadChatHistory(workspaceId, storage, fallbackFactory) {
  const key = getChatHistoryKey(workspaceId);
  try {
    const raw = storage?.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed) && parsed.length > 0) {
        return parsed;
      }
    }
  } catch {
    // Ignore malformed JSON and fall back to default greeting
  }
  return typeof fallbackFactory === 'function' ? fallbackFactory() : [];
}

/**
 * Persist chat messages for a workspace (including global 'default').
 */
export function saveChatHistory(workspaceId, messages, storage) {
  if (!storage || !Array.isArray(messages)) return false;
  const key = getChatHistoryKey(workspaceId);
  try {
    storage.setItem(key, JSON.stringify(messages));
    return true;
  } catch {
    return false;
  }
}

/**
 * Canonical identifier for deduplicating and removing selected papers.
 */
export function getPaperIdentity(paperOrId) {
  if (!paperOrId) return '';
  if (typeof paperOrId === 'string') return paperOrId.trim();
  return String(
    paperOrId.id ||
      paperOrId.canonical_id ||
      paperOrId.arxiv_id ||
      paperOrId.doi ||
      paperOrId.title ||
      ''
  ).trim();
}

/**
 * Add a paper to selection while preventing duplicates and enforcing max limit.
 * Returns { next, status: 'added' | 'duplicate' | 'limit_reached' | 'invalid' }.
 */
export function addPaperToSelection(currentList, paper, max = MAX_SELECTED_PAPERS) {
  const list = Array.isArray(currentList) ? currentList : [];
  const targetId = getPaperIdentity(paper);
  if (!targetId) {
    return { next: list, status: 'invalid' };
  }
  if (list.some((item) => getPaperIdentity(item) === targetId)) {
    return { next: list, status: 'duplicate' };
  }
  if (list.length >= max) {
    return { next: list, status: 'limit_reached' };
  }
  return { next: [...list, paper], status: 'added' };
}

/**
 * Remove a paper (by object or identifier string) from selection.
 */
export function removePaperFromSelection(currentList, paperOrId) {
  const list = Array.isArray(currentList) ? currentList : [];
  const targetId = getPaperIdentity(paperOrId);
  if (!targetId) return list;
  return list.filter((item) => getPaperIdentity(item) !== targetId);
}

/**
 * Toggle a paper in or out of selection.
 */
export function togglePaperInSelection(currentList, paper, max = MAX_SELECTED_PAPERS) {
  const list = Array.isArray(currentList) ? currentList : [];
  const targetId = getPaperIdentity(paper);
  if (!targetId) return { next: list, status: 'invalid' };
  if (list.some((item) => getPaperIdentity(item) === targetId)) {
    return { next: removePaperFromSelection(list, targetId), status: 'removed' };
  }
  return addPaperToSelection(list, paper, max);
}

/**
 * Create a normalized citation navigation target for jumping from chat/evidence to PaperReaderView.
 */
export function createCitationTarget({ paperId, page = 1, excerpt = '', highlight_rects = [] } = {}) {
  if (!paperId) return null;
  const parsedPage = Number.parseInt(page, 10);
  return {
    paperId: String(paperId),
    page: Number.isFinite(parsedPage) && parsedPage > 0 ? parsedPage : 1,
    excerpt: typeof excerpt === 'string' ? excerpt : '',
    highlight_rects: Array.isArray(highlight_rects) ? highlight_rects : [],
  };
}

export const UPLOADED_PAPERS_STORAGE_KEY = 'rc_uploaded_papers';

/**
 * Load locally tracked uploaded PDF metadata records.
 */
export function getUploadedPapers(storage) {
  if (!storage) return [];
  try {
    const raw = storage.getItem(UPLOADED_PAPERS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

/**
 * Record newly uploaded PDF metadata in localStorage (deduplicated, newest first, capped at 50).
 */
export function recordUploadedPapers(papers, storage) {
  if (!storage) return [];
  const incoming = (Array.isArray(papers) ? papers : [papers]).filter(Boolean);
  if (incoming.length === 0) return getUploadedPapers(storage);

  const existing = getUploadedPapers(storage);
  const next = [...existing];

  for (const p of incoming) {
    const id = getPaperIdentity(p);
    if (!id) continue;
    const compact = {
      id: p.id || id,
      title: p.title || 'Untitled PDF',
      authors: Array.isArray(p.authors) ? p.authors.slice(0, 6) : p.authors ? [p.authors] : [],
      year: p.year || null,
      abstract: p.abstract ? String(p.abstract).slice(0, 500) : '',
      total_pages: p.total_pages || null,
      primary_source: 'Uploaded File',
      source: 'Uploaded File',
      uploaded_at: p.uploaded_at || new Date().toISOString(),
    };
    const existingIdx = next.findIndex((item) => getPaperIdentity(item) === id);
    if (existingIdx !== -1) {
      next.splice(existingIdx, 1);
    }
    next.unshift(compact);
  }

  const capped = next.slice(0, 50);
  try {
    storage.setItem(UPLOADED_PAPERS_STORAGE_KEY, JSON.stringify(capped));
  } catch {
    // Ignore storage quota errors
  }
  return capped;
}

/**
 * Derive recent conversations from persisted localStorage chat histories (no fabricated data).
 */
export function listRecentConversations(workspaces = [], storage) {
  if (!storage) return [];
  const candidates = [
    { workspaceId: null, title: 'Global Research Chat' },
    ...(Array.isArray(workspaces) ? workspaces : []).map((ws) => ({
      workspaceId: ws.id,
      title: ws.title || 'Untitled Workspace',
    })),
  ];

  const conversations = [];
  for (const cand of candidates) {
    const key = getChatHistoryKey(cand.workspaceId);
    try {
      const raw = storage.getItem(key);
      if (!raw) continue;
      const msgs = JSON.parse(raw);
      if (!Array.isArray(msgs) || msgs.length === 0) continue;

      // Only count conversations that have at least one user message or non-initial turn
      const hasUserTurn = msgs.some((m) => m?.role === 'user');
      if (!hasUserTurn && msgs.length <= 1) continue;

      const lastMsg = msgs[msgs.length - 1];
      const lastUserMsg = [...msgs].reverse().find((m) => m?.role === 'user') || lastMsg;
      conversations.push({
        key,
        workspaceId: cand.workspaceId,
        title: cand.title,
        messageCount: msgs.length,
        preview: String(lastUserMsg?.content || '').slice(0, 110),
        updatedAt: lastMsg?.timestamp || null,
      });
    } catch {
      // Skip malformed chat entry
    }
  }

  return conversations.sort((a, b) => {
    const ta = a.updatedAt ? Date.parse(a.updatedAt) : 0;
    const tb = b.updatedAt ? Date.parse(b.updatedAt) : 0;
    return tb - ta;
  });
}

/**
 * Normalize backend citation objects (from /api/v1/chat/message or /api/v1/papers/:id/chat)
 * into the shape expected by CitationChip, EvidenceInspectionPanel, and EvidenceDrawer.
 * Never fabricates citations when the backend returns none.
 */
export function normalizeChatCitations(citations, paper = null) {
  if (!Array.isArray(citations) || citations.length === 0) return [];
  const defaultPaperId = paper ? getPaperIdentity(paper) : null;
  const defaultPaperTitle = paper?.title || null;

  return citations
    .filter(Boolean)
    .map((c, idx) => {
      const page = Number.parseInt(c.page || c.page_number, 10);
      const validPage = Number.isFinite(page) && page > 0 ? page : 1;
      const quote = c.quote || c.excerpt || c.content || '';
      const section = c.section || '';
      return {
        id: c.id || c.chunk_id || `cite-${validPage}-${idx}`,
        type: c.type || 'text',
        page: validPage,
        section,
        quote,
        label: c.label || (section ? `p.${validPage} · ${section.slice(0, 22)}` : `p.${validPage}`),
        score: typeof c.score === 'number' ? c.score : null,
        highlight_rects: Array.isArray(c.highlight_rects) ? c.highlight_rects : [],
        paper_id: c.paper_id || defaultPaperId,
        paper_title: c.paper_title || defaultPaperTitle,
      };
    });
}

/**
 * Multi-conversation localStorage helpers (scoped per workspace + global 'default').
 * Note: Backend does not provide DB-backed chat threads; all storage is browser-local.
 */
export function getChatThreadsKey(workspaceId) {
  return `rc_chat_threads_${workspaceId || 'default'}`;
}

export function createChatThread(title = 'New conversation', messages = []) {
  const now = new Date().toISOString();
  return {
    id: `thread-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
    title: String(title || 'New conversation').trim() || 'New conversation',
    messages: Array.isArray(messages) ? messages : [],
    createdAt: now,
    updatedAt: now,
  };
}

export function loadChatThreads(workspaceId, storage) {
  if (!storage) return [];
  const key = getChatThreadsKey(workspaceId);
  try {
    const raw = storage.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed) && parsed.length > 0) {
        return parsed;
      }
    }
  } catch {
    // Ignore malformed thread payload
  }

  // Seamless one-time migration from legacy single-history key
  const legacy = loadChatHistory(workspaceId, storage, () => []);
  if (Array.isArray(legacy) && legacy.length > 0) {
    const firstUser = legacy.find((m) => m?.role === 'user');
    const title = firstUser?.content
      ? String(firstUser.content).trim().slice(0, 42)
      : 'Imported conversation';
    return [createChatThread(title, legacy)];
  }
  return [];
}

export function saveChatThreads(workspaceId, threads, storage, activeThreadId = null) {
  if (!storage || !Array.isArray(threads)) return false;
  const key = getChatThreadsKey(workspaceId);
  try {
    storage.setItem(key, JSON.stringify(threads));
    // Mirror active thread into legacy key so OverviewView Recent Conversations stays compatible
    const active =
      threads.find((t) => t.id === activeThreadId) ||
      threads[0] ||
      null;
    if (active && Array.isArray(active.messages)) {
      saveChatHistory(workspaceId, active.messages, storage);
    }
    return true;
  } catch {
    return false;
  }
}

export function renameChatThread(threads, threadId, newTitle) {
  const clean = String(newTitle || '').trim();
  if (!clean) return Array.isArray(threads) ? threads : [];
  return (Array.isArray(threads) ? threads : []).map((t) =>
    t.id === threadId ? { ...t, title: clean, updatedAt: new Date().toISOString() } : t
  );
}

export function deleteChatThread(threads, threadId) {
  return (Array.isArray(threads) ? threads : []).filter((t) => t.id !== threadId);
}
