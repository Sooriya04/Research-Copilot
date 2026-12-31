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
    paperOrId.library_paper_id ||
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
        paper_index: c.paper_index ?? c.index ?? null,
        evidence_level: c.evidence_level || 'full_text',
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

// ── Server-backed Chat Threads API & One-Time Migration ──────────────────────

export const THREADS_MIGRATED_FLAG_KEY = 'rc_threads_migrated_v1';

async function readApiError(res, fallbackMessage) {
  try {
    const text = await res.text();
    if (!text) return fallbackMessage;
    try {
      const parsed = JSON.parse(text);
      if (parsed?.detail) {
        return typeof parsed.detail === 'string' ? parsed.detail : JSON.stringify(parsed.detail);
      }
    } catch {
      // plain text error body
    }
    return text;
  } catch {
    return fallbackMessage;
  }
}

export async function fetchChatThreads(
  workspaceId = null,
  { limit = 50, offset = 0, fetchFn = fetch, signal } = {}
) {
  const params = new URLSearchParams();
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  if (workspaceId && workspaceId !== 'default') {
    params.set('workspace_id', workspaceId);
  }
  const res = await fetchFn(`/api/v1/chat/threads?${params.toString()}`, { signal });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to load chat threads (${res.status})`));
  }
  const data = await res.json();
  return {
    threads: Array.isArray(data?.threads) ? data.threads : [],
    total: Number(data?.total || 0),
    limit: Number(data?.limit || limit),
    offset: Number(data?.offset || offset),
  };
}

export async function createRemoteChatThread(
  { workspaceId = null, title = 'New Chat', paperId = null, clientId = null, systemPrompt = '' } = {},
  { fetchFn = fetch } = {}
) {
  const payload = { title: String(title || 'New Chat').trim() || 'New Chat' };
  if (workspaceId && workspaceId !== 'default') {
    payload.workspace_id = workspaceId;
  }
  if (paperId) {
    payload.paper_id = paperId;
  }
  if (clientId) {
    payload.client_id = clientId;
  }
  const cleanPrompt = String(systemPrompt || '').trim();
  if (cleanPrompt) {
    payload.system_prompt = cleanPrompt;
  }
  const res = await fetchFn('/api/v1/chat/threads', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to create chat thread (${res.status})`));
  }
  return res.json();
}

export async function updateRemoteChatThread(threadId, patch = {}, { fetchFn = fetch } = {}) {
  const body = {};
  if (patch.title !== undefined) {
    const cleanTitle = String(patch.title || '').trim();
    if (!cleanTitle) throw new Error('Thread title cannot be empty.');
    body.title = cleanTitle;
  }
  if (patch.system_prompt !== undefined) {
    body.system_prompt = patch.system_prompt === null ? '' : String(patch.system_prompt);
  }
  const mockActive =
    (typeof globalThis !== 'undefined' && globalThis.__RC_CHAT_MOCK__ === true) ||
    (typeof import.meta !== 'undefined' && import.meta.env?.VITE_CHAT_MOCK === '1');
  if (mockActive) {
    return {
      id: threadId,
      ...(body.title !== undefined ? { title: body.title } : {}),
      ...(body.system_prompt !== undefined ? { system_prompt: body.system_prompt.trim() || null } : {}),
    };
  }
  const res = await fetchFn(`/api/v1/chat/threads/${encodeURIComponent(threadId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to update chat thread (${res.status})`));
  }
  return res.json();
}

export async function renameRemoteChatThread(threadId, newTitle, { fetchFn = fetch } = {}) {
  return updateRemoteChatThread(threadId, { title: newTitle }, { fetchFn });
}

export async function deleteRemoteChatThread(threadId, { fetchFn = fetch } = {}) {
  const res = await fetchFn(`/api/v1/chat/threads/${encodeURIComponent(threadId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to delete chat thread (${res.status})`));
  }
  return res.json();
}

export async function fetchThreadMessages(
  threadId,
  { limit = 50, beforeId = null, fetchFn = fetch, signal } = {}
) {
  const params = new URLSearchParams();
  params.set('limit', String(limit));
  if (beforeId != null) {
    params.set('before_id', String(beforeId));
  }
  const res = await fetchFn(
    `/api/v1/chat/threads/${encodeURIComponent(threadId)}/messages?${params.toString()}`,
    { signal }
  );
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to load thread messages (${res.status})`));
  }
  const data = await res.json();
  return {
    thread_id: data?.thread_id || threadId,
    messages: Array.isArray(data?.messages) ? data.messages : [],
    has_more: Boolean(data?.has_more),
    next_before_id: data?.next_before_id ?? null,
    limit: Number(data?.limit || limit),
  };
}

function collectStorageKeys(storage) {
  if (!storage) return [];
  if (typeof storage.length === 'number' && typeof storage.key === 'function') {
    const keys = [];
    for (let i = 0; i < storage.length; i += 1) {
      const k = storage.key(i);
      if (k) keys.push(k);
    }
    return keys;
  }
  return Object.keys(storage);
}

/**
 * Collect legacy localStorage chat threads (`rc_chat_threads_*` and `rc_chat_history_*`).
 * Never mutates or deletes existing localStorage entries.
 */
export function collectLegacyChatThreads(storage) {
  if (!storage) return [];
  const keys = collectStorageKeys(storage);
  const threadsByKey = new Map();
  const seenClientIds = new Set();
  const collected = [];

  for (const key of keys) {
    if (!key.startsWith('rc_chat_threads_')) continue;
    const wsKey = key.slice('rc_chat_threads_'.length) || 'default';
    const workspaceId = wsKey === 'default' ? null : wsKey;
    try {
      const raw = storage.getItem(key);
      if (!raw) continue;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) continue;
      threadsByKey.set(wsKey, parsed.length);
      for (let i = 0; i < parsed.length; i += 1) {
        const item = parsed[i];
        if (!item || typeof item !== 'object') continue;
        const cid = String(item.client_id || item.id || `legacy-${wsKey}-${i}`).trim();
        if (!cid || seenClientIds.has(cid)) continue;
        seenClientIds.add(cid);
        collected.push({
          ...item,
          id: cid,
          workspace_id: item.workspace_id ?? workspaceId,
        });
      }
    } catch {
      // Skip malformed legacy payload
    }
  }

  for (const key of keys) {
    if (!key.startsWith('rc_chat_history_')) continue;
    const wsKey = key.slice('rc_chat_history_'.length) || 'default';
    if ((threadsByKey.get(wsKey) || 0) > 0) continue;
    const workspaceId = wsKey === 'default' ? null : wsKey;
    try {
      const raw = storage.getItem(key);
      if (!raw) continue;
      const msgs = JSON.parse(raw);
      if (!Array.isArray(msgs) || msgs.length === 0) continue;
      const cid = `legacy-history-${wsKey}`;
      if (seenClientIds.has(cid)) continue;
      seenClientIds.add(cid);
      const firstUser = msgs.find((m) => m?.role === 'user');
      const title = firstUser?.content
        ? String(firstUser.content).trim().slice(0, 60)
        : 'Imported conversation';
      collected.push({
        id: cid,
        workspace_id: workspaceId,
        title: title || 'Imported conversation',
        messages: msgs.filter((m) => m && typeof m === 'object' && m.role),
      });
    } catch {
      // Skip malformed legacy history payload
    }
  }

  return collected;
}

/**
 * One-time migration of legacy localStorage chat threads to POST /api/v1/chat/threads/import.
 * Sets `rc_threads_migrated_v1` ONLY after a successful response and keeps localStorage intact as backup.
 */
export async function migrateLegacyChatThreadsOnce({ storage, fetchFn = fetch } = {}) {
  if (!storage) return { migrated: false, reason: 'no_storage' };
  if (storage.getItem(THREADS_MIGRATED_FLAG_KEY) === 'true') {
    return { migrated: false, reason: 'already_migrated' };
  }

  const legacyThreads = collectLegacyChatThreads(storage);
  if (legacyThreads.length === 0) {
    storage.setItem(THREADS_MIGRATED_FLAG_KEY, 'true');
    return { migrated: false, reason: 'empty', imported_count: 0, skipped_count: 0 };
  }

  const res = await fetchFn('/api/v1/chat/threads/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ threads: legacyThreads }),
  });

  if (!res.ok) {
    throw new Error(await readApiError(res, `Legacy chat migration failed (${res.status})`));
  }

  const result = await res.json();
  storage.setItem(THREADS_MIGRATED_FLAG_KEY, 'true');
  return {
    migrated: true,
    imported_count: Number(result?.imported_count || 0),
    skipped_count: Number(result?.skipped_count || 0),
  };
}

// ── Server-backed Library API & One-Time Uploaded Papers Migration ───────────

export const LIBRARY_UPLOADED_MIGRATED_FLAG_KEY = 'rc_library_uploaded_migrated_v1';

export async function fetchLibraryPapers(
  { origin = null, saved = null, workspaceId = null, q = null, limit = 100, offset = 0, fetchFn = fetch, signal } = {}
) {
  const params = new URLSearchParams();
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  if (origin) params.set('origin', origin);
  if (saved !== null && saved !== undefined) params.set('saved', String(Boolean(saved)));
  if (workspaceId) params.set('workspace_id', workspaceId);
  if (q && String(q).trim()) params.set('q', String(q).trim());

  const res = await fetchFn(`/api/v1/workbench/papers?${params.toString()}`, { signal });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to load library papers (${res.status})`));
  }
  const data = await res.json();
  return {
    papers: Array.isArray(data?.papers) ? data.papers : [],
    total: Number(data?.total || 0),
    limit: Number(data?.limit || limit),
    offset: Number(data?.offset || offset),
  };
}

export async function upsertLibraryPaper(paper, { workspaceId = null, isSaved = null, origin = null, fetchFn = fetch } = {}) {
  const payload = {
    id: paper?.library_paper_id || paper?.id || paper?.canonical_id || undefined,
    title: paper?.title || 'Untitled Paper',
    authors: Array.isArray(paper?.authors) ? paper.authors.map((a) => (typeof a === 'string' ? a : a?.name || '')).filter(Boolean) : [],
    year: paper?.year || undefined,
    doi: paper?.doi || undefined,
    arxiv_id: paper?.arxiv_id || undefined,
    abstract: paper?.abstract || undefined,
    url: paper?.url || undefined,
    pdf_url: paper?.pdf_url || undefined,
    origin: origin || paper?.origin || undefined,
    total_pages: paper?.total_pages || paper?.page_count || undefined,
  };
  if (isSaved !== null && isSaved !== undefined) {
    payload.is_saved = Boolean(isSaved);
  }
  if (workspaceId) {
    payload.workspace_id = workspaceId;
  }

  const res = await fetchFn('/api/v1/workbench/papers', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to save library paper (${res.status})`));
  }
  return res.json();
}

export async function patchLibraryPaper(paperId, updates, { fetchFn = fetch } = {}) {
  const res = await fetchFn(`/api/v1/workbench/papers/${encodeURIComponent(paperId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(updates || {}),
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to update library paper (${res.status})`));
  }
  return res.json();
}

export async function deleteLibraryPaper(paperId, { fetchFn = fetch } = {}) {
  const res = await fetchFn(`/api/v1/workbench/papers/${encodeURIComponent(paperId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to delete library paper (${res.status})`));
  }
  return res.json();
}

export async function linkPaperToWorkspace(paperId, workspaceId, { fetchFn = fetch } = {}) {
  const res = await fetchFn(
    `/api/v1/workbench/papers/${encodeURIComponent(paperId)}/workspaces/${encodeURIComponent(workspaceId)}`,
    { method: 'PUT' }
  );
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to add paper to workspace (${res.status})`));
  }
  return res.json();
}

export async function unlinkPaperFromWorkspace(paperId, workspaceId, { fetchFn = fetch } = {}) {
  const res = await fetchFn(
    `/api/v1/workbench/papers/${encodeURIComponent(paperId)}/workspaces/${encodeURIComponent(workspaceId)}`,
    { method: 'DELETE' }
  );
  if (!res.ok) {
    throw new Error(await readApiError(res, `Failed to remove paper from workspace (${res.status})`));
  }
  return res.json();
}

/**
 * One-time migration of legacy `rc_uploaded_papers` metadata from localStorage to POST /api/v1/library/papers.
 * Sets `rc_library_uploaded_migrated_v1` ONLY after all legacy items import successfully.
 * Keeps `rc_uploaded_papers` intact in localStorage as backup.
 */
export async function migrateUploadedPapersOnce({ storage, fetchFn = fetch } = {}) {
  if (!storage) return { migrated: false, reason: 'no_storage' };
  if (storage.getItem(LIBRARY_UPLOADED_MIGRATED_FLAG_KEY) === 'true') {
    return { migrated: false, reason: 'already_migrated' };
  }

  const legacy = getUploadedPapers(storage);
  if (legacy.length === 0) {
    storage.setItem(LIBRARY_UPLOADED_MIGRATED_FLAG_KEY, 'true');
    return { migrated: false, reason: 'empty', imported_count: 0 };
  }

  let importedCount = 0;
  for (const item of legacy) {
    if (!item || typeof item !== 'object') continue;
    await upsertLibraryPaper(
      {
        id: item.library_paper_id || item.id,
        title: item.title || 'Untitled Uploaded Paper',
        authors: Array.isArray(item.authors) ? item.authors : [],
        year: item.year || null,
        doi: item.doi || null,
        arxiv_id: item.arxiv_id || null,
        abstract: item.abstract || '',
        total_pages: item.total_pages || 1,
      },
      { origin: 'uploaded', fetchFn }
    );
    importedCount += 1;
  }

  storage.setItem(LIBRARY_UPLOADED_MIGRATED_FLAG_KEY, 'true');
  return { migrated: true, imported_count: importedCount };
}
