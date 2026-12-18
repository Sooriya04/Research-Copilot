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
