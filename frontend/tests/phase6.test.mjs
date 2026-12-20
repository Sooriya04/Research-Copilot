import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { savePapersToWorkspaceLibrary } from '../src/utils/paperActions.js';
import { getPaperIdentity } from '../src/utils/researchState.js';
import {
  PRIMARY_NAV_ITEMS,
  PRIMARY_SHORTCUT_ROUTES,
  COMMAND_PALETTE_ITEMS,
  getExpandedParentKeys,
  isNavItemActive,
} from '../src/components/layout/navConfig.js';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('Phase 6 D1: AppContext deleteWorkspace cleans up orphaned chat keys', () => {
  const src = fs.readFileSync(path.resolve('src/context/AppContext.jsx'), 'utf8');
  assert.ok(src.includes('rc_chat_threads_${wsId}'));
  assert.ok(src.includes('rc_chat_history_${wsId}'));
});

test('Phase 6 D2: ChatView handleDeleteThread avoids nested state setter inside updater', () => {
  const src = fs.readFileSync(path.resolve('src/views/ChatView.jsx'), 'utf8');
  const fnMatch = src.match(/const handleDeleteThread[\s\S]*?\n  \};/);
  assert.ok(fnMatch, 'handleDeleteThread must exist');
  assert.equal(fnMatch[0].includes('setThreads((prev)'), false, 'Must compute next thread list outside setThreads updater');
});

test('Phase 6 D3: savePapersToWorkspaceLibrary compacts localStorage entries and caps at 30', async () => {
  const storage = createMemoryStorage();
  const hugeMarkdown = 'x'.repeat(20000);
  const okFetch = async (url, opts) => ({
    ok: true,
    json: async () => ({ id: 'ws-1', title: 'WS', state_json: JSON.parse(opts.body).state_json }),
  });

  const papers = Array.from({ length: 35 }, (_, i) => ({
    id: `p-${i}`,
    title: `Paper ${i}`,
    abstract: 'a'.repeat(1000),
    markdown: hugeMarkdown,
    authors: ['A', 'B', 'C', 'D', 'E', 'F', 'G'],
  }));

  const res = await savePapersToWorkspaceLibrary(
    papers,
    { id: 'ws-1', title: 'WS', state_json: {} },
    { fetchFn: okFetch, storage }
  );
  assert.equal(res.ok, true);

  const cached = JSON.parse(storage.getItem('rc_ws_ws-1_search_results'));
  assert.equal(cached.length, 30);
  assert.equal(cached[0].markdown, undefined, 'markdown must be stripped from localStorage cache');
  assert.equal(cached[0].abstract.length, 300, 'abstract must be capped at 300 chars');
  assert.equal(cached[0].authors.length, 5, 'authors must be capped at 5 entries');
});

test('Phase 6 D4: PaperReaderView guards pendingCitationTarget against stale paper mismatch', () => {
  const src = fs.readFileSync(path.resolve('src/views/PaperReaderView.jsx'), 'utf8');
  assert.ok(src.includes('pendingCitationTarget.paperId && currentDoc'));
  assert.ok(src.includes('docIds.some'));
});

test('Phase 6: All 21 required routes & aliases are registered in App.jsx and matched by navConfig', () => {
  const appSrc = fs.readFileSync(path.resolve('src/App.jsx'), 'utf8');
  const requiredRoutes = [
    '/',
    '/overview',
    '/search',
    '/search-results',
    '/library',
    '/workspaces',
    '/create',
    '/pdf-inspector',
    '/novelty',
    '/analysis',
    '/novelty-studio',
    '/research-gaps',
    '/compare',
    '/matrix',
    '/paper-comparison',
    '/knowledge-graph',
    '/litgraph',
    '/experiment-studio',
    '/manuscript',
    '/chat',
    '/settings',
  ];

  for (const r of requiredRoutes) {
    assert.ok(appSrc.includes(`path="${r}"`), `Missing route in App.jsx: ${r}`);
    if (r !== '/settings') {
      const anyActive = PRIMARY_NAV_ITEMS.some((item) => isNavItemActive(item, r));
      assert.equal(anyActive, true, `No primary nav item highlights for route: ${r}`);
    }
  }

  // Exact user-requested primary nav & shortcut order
  assert.deepEqual(
    PRIMARY_NAV_ITEMS.map((i) => i.label),
    ['Home', 'Discover', 'Research Analysis', 'Research Chat', 'Library']
  );
  assert.deepEqual(PRIMARY_SHORTCUT_ROUTES, ['/', '/search', '/novelty', '/chat', '/library']);
  assert.deepEqual(getExpandedParentKeys('/pdf-inspector'), ['analysis']);
  assert.ok(COMMAND_PALETTE_ITEMS.length >= 13);
});

test('Ponytail audit fixes: getPaperIdentity prefers library_paper_id and frontend guards hold', () => {
  assert.equal(
    getPaperIdentity({ id: 'upload-slug', library_paper_id: 'upload-sha256' }),
    'upload-sha256'
  );

  const chatSrc = fs.readFileSync(path.resolve('src/views/ChatView.jsx'), 'utf8');
  assert.ok(chatSrc.includes('.filter((m) => !m?.errorInfo)'));
  assert.ok(chatSrc.includes('messagesAbortRef'));
  assert.ok(chatSrc.includes('loadedWsKeyRef.current !== requestWsKey') || chatSrc.includes('loadedWsKeyRef.current === requestWsKey'));
  assert.ok(chatSrc.includes('uploadSinglePdf'));

  const libSrc = fs.readFileSync(path.resolve('src/views/LibraryView.jsx'), 'utf8');
  assert.ok(libSrc.includes('/^https?:\\/\\//i'));
  assert.ok(libSrc.includes('handleLoadMoreLibrary'));

  const readerSrc = fs.readFileSync(path.resolve('src/views/PaperReaderView.jsx'), 'utf8');
  assert.ok(readerSrc.includes('isStaleBlob'));

  const overviewSrc = fs.readFileSync(path.resolve('src/views/OverviewView.jsx'), 'utf8');
  assert.ok(overviewSrc.includes('fetchLibraryPapers'));
});
