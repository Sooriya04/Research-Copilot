import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  MAX_SELECTED_PAPERS,
  getChatHistoryKey,
  loadChatHistory,
  saveChatHistory,
  addPaperToSelection,
  removePaperFromSelection,
  togglePaperInSelection,
  createCitationTarget,
} from '../src/utils/researchState.js';
import { PRIMARY_NAV_ITEMS, isNavItemActive } from '../src/components/layout/navConfig.js';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('Chat persistence: isolates and reloads history across workspace changes', () => {
  const storage = createMemoryStorage();
  const wsAMessages = [{ id: '1', role: 'user', content: 'Workspace A question' }];
  const wsBMessages = [{ id: '2', role: 'user', content: 'Workspace B question' }];

  saveChatHistory('ws-a', wsAMessages, storage);
  saveChatHistory('ws-b', wsBMessages, storage);

  assert.equal(getChatHistoryKey('ws-a'), 'rc_chat_history_ws-a');
  assert.deepEqual(loadChatHistory('ws-a', storage, () => []), wsAMessages);
  assert.deepEqual(loadChatHistory('ws-b', storage, () => []), wsBMessages);
});

test('Chat persistence: saves and loads global workspace chat under default key', () => {
  const storage = createMemoryStorage();
  const globalMessages = [{ id: 'g1', role: 'user', content: 'Global research query' }];

  assert.equal(getChatHistoryKey(null), 'rc_chat_history_default');
  assert.equal(saveChatHistory(null, globalMessages, storage), true);
  assert.deepEqual(loadChatHistory(null, storage, () => []), globalMessages);
  assert.deepEqual(loadChatHistory('missing-ws', storage, () => [{ id: 'fallback' }]), [{ id: 'fallback' }]);
});

test('ChatView dark-mode user message contrast uses subtle surface token instead of accent-primary', () => {
  const msgPath = path.resolve('src/components/chat/ChatMessage.jsx');
  const cssPath = path.resolve('src/styles/styles.css');
  const source = fs.readFileSync(msgPath, 'utf8');
  const css = fs.readFileSync(cssPath, 'utf8');
  assert.ok(source.includes('rc-chat-user-bubble'), 'User message must use rc-chat-user-bubble');
  assert.ok(css.includes('.rc-chat-user-bubble'), 'CSS must define .rc-chat-user-bubble');
  assert.equal(source.includes("isUser ? 'var(--accent-primary"), false, 'User bubble must not use --accent-primary');
});

test('Paper selection: adds, removes, prevents duplicates, and enforces max limit of 5', () => {
  let list = [];
  for (let i = 1; i <= 5; i += 1) {
    const res = addPaperToSelection(list, { id: `p${i}`, title: `Paper ${i}` });
    assert.equal(res.status, 'added');
    list = res.next;
  }
  assert.equal(list.length, MAX_SELECTED_PAPERS);

  // Duplicate by id or arxiv_id
  const dup = addPaperToSelection(list, { id: 'p2', title: 'Paper 2' });
  assert.equal(dup.status, 'duplicate');
  assert.equal(dup.next.length, 5);

  // Limit reached on 6th paper
  const overLimit = addPaperToSelection(list, { id: 'p6', title: 'Paper 6' });
  assert.equal(overLimit.status, 'limit_reached');
  assert.equal(overLimit.next.length, 5);

  // Remove paper by id and toggle back in
  const afterRemove = removePaperFromSelection(list, 'p3');
  assert.equal(afterRemove.length, 4);
  assert.equal(afterRemove.some((p) => p.id === 'p3'), false);

  const toggledIn = togglePaperInSelection(afterRemove, { id: 'p6', title: 'Paper 6' });
  assert.equal(toggledIn.status, 'added');
  assert.equal(toggledIn.next.length, 5);

  const toggledOut = togglePaperInSelection(toggledIn.next, { id: 'p6', title: 'Paper 6' });
  assert.equal(toggledOut.status, 'removed');
  assert.equal(toggledOut.next.length, 4);
});

test('Citation navigation state normalizes paperId, page, excerpt, and highlight_rects', () => {
  assert.equal(createCitationTarget({ page: 3 }), null);

  const target = createCitationTarget({
    paperId: 'arxiv:2312.00752',
    page: '4',
    excerpt: 'Selective state space model',
    highlight_rects: [{ x: 0.1, y: 0.2, w: 0.3, h: 0.05 }],
  });

  assert.deepEqual(target, {
    paperId: 'arxiv:2312.00752',
    page: 4,
    excerpt: 'Selective state space model',
    highlight_rects: [{ x: 0.1, y: 0.2, w: 0.3, h: 0.05 }],
  });

  const fallbackPage = createCitationTarget({ paperId: 'p1', page: -2 });
  assert.equal(fallbackPage.page, 1);
  assert.deepEqual(fallbackPage.highlight_rects, []);
});

test('Sidebar navigation exposes 5 primary destinations and preserves legacy route compatibility', () => {
  assert.deepEqual(
    PRIMARY_NAV_ITEMS.map((item) => item.label),
    ['Home', 'Discover', 'Research Analysis', 'Research Chat', 'Library']
  );

  const byKey = Object.fromEntries(PRIMARY_NAV_ITEMS.map((i) => [i.key, i]));

  assert.equal(isNavItemActive(byKey.home, '/'), true);
  assert.equal(isNavItemActive(byKey.home, '/overview'), true);
  assert.equal(isNavItemActive(byKey.home, '/search'), false);

  assert.equal(isNavItemActive(byKey.discover, '/search'), true);
  assert.equal(isNavItemActive(byKey.discover, '/search-results'), true);
  assert.equal(isNavItemActive(byKey.discover, '/litgraph'), true);

  assert.equal(isNavItemActive(byKey.library, '/workspaces'), true);
  assert.equal(isNavItemActive(byKey.library, '/create'), true);
  assert.equal(isNavItemActive(byKey.analysis, '/pdf-inspector/arxiv-123'), true);

  assert.equal(isNavItemActive(byKey.chat, '/chat'), true);

  assert.equal(isNavItemActive(byKey.analysis, '/novelty'), true);
  assert.equal(isNavItemActive(byKey.analysis, '/compare'), true);
  assert.equal(isNavItemActive(byKey.analysis, '/knowledge-graph'), true);
  assert.equal(isNavItemActive(byKey.analysis, '/experiment-studio'), true);
  assert.equal(isNavItemActive(byKey.analysis, '/manuscript'), true);
});
