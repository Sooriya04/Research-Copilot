import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  UPLOADED_PAPERS_STORAGE_KEY,
  getUploadedPapers,
  recordUploadedPapers,
  listRecentConversations,
  saveChatHistory,
} from '../src/utils/researchState.js';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('Uploaded papers helper records, deduplicates, and returns newest first', () => {
  const storage = createMemoryStorage();
  assert.deepEqual(getUploadedPapers(storage), []);

  recordUploadedPapers(
    [
      { id: 'up-1', title: 'First Paper', total_pages: 8 },
      { id: 'up-2', title: 'Second Paper', total_pages: 12 },
    ],
    storage
  );
  recordUploadedPapers([{ id: 'up-1', title: 'First Paper', total_pages: 8 }], storage);

  const list = getUploadedPapers(storage);
  assert.equal(list.length, 2);
  assert.equal(list[0].id, 'up-1');
  assert.equal(list[0].primary_source, 'Uploaded File');
  assert.ok(storage.getItem(UPLOADED_PAPERS_STORAGE_KEY));
});

test('listRecentConversations derives only real persisted conversations with user turns', () => {
  const storage = createMemoryStorage();
  const workspaces = [
    { id: 'ws-1', title: 'Transformers' },
    { id: 'ws-2', title: 'Empty WS' },
  ];

  // Global conversation with user turn
  saveChatHistory(
    null,
    [
      { id: 'a0', role: 'assistant', content: 'Welcome', timestamp: '2026-12-18T10:00:00Z' },
      { id: 'u1', role: 'user', content: 'Explain RoPE embeddings', timestamp: '2026-12-18T10:05:00Z' },
    ],
    storage
  );

  // Workspace 1 conversation
  saveChatHistory(
    'ws-1',
    [{ id: 'u2', role: 'user', content: 'Compare Mamba vs Attention', timestamp: '2026-12-18T11:00:00Z' }],
    storage
  );

  // Workspace 2 has only greeting (no user turn) -> should not appear
  saveChatHistory(
    'ws-2',
    [{ id: 'init', role: 'assistant', content: 'Welcome', timestamp: '2026-12-18T12:00:00Z' }],
    storage
  );

  const recents = listRecentConversations(workspaces, storage);
  assert.equal(recents.length, 2);
  assert.equal(recents[0].workspaceId, 'ws-1');
  assert.equal(recents[0].preview, 'Compare Mamba vs Attention');
  assert.equal(recents[1].workspaceId, null);
  assert.equal(recents[1].title, 'Global Research Chat');
});

test('OverviewView (Home) includes Quick Actions, Recent Papers, Recent Conversations, and Workspaces', () => {
  const overviewSrc = fs.readFileSync(path.resolve('src/views/OverviewView.jsx'), 'utf8');
  assert.ok(overviewSrc.includes('Import Papers'));
  assert.ok(overviewSrc.includes('Discover Papers'));
  assert.ok(overviewSrc.includes('Start Research'));
  assert.ok(overviewSrc.includes('Recently Accessed Papers'));
  assert.ok(overviewSrc.includes('Recent Conversations'));
  assert.ok(overviewSrc.includes('openImportModal'));
  assert.ok(overviewSrc.includes('openPaperModal'));
});

test('LibraryView supports Uploaded Papers, Saved Papers, Collections, SelectionActionBar, and ImportModal', () => {
  const libSrc = fs.readFileSync(path.resolve('src/views/LibraryView.jsx'), 'utf8');
  assert.ok(libSrc.includes('Uploaded Papers'));
  assert.ok(libSrc.includes('Saved Papers'));
  assert.ok(libSrc.includes('Collections'));
  assert.ok(libSrc.includes('/api/v1/workbench/library'));
  assert.ok(libSrc.includes('SelectionActionBar'));
  assert.ok(libSrc.includes('openImportModal'));
  assert.ok(libSrc.includes('openPaperModal'));
  assert.ok(libSrc.includes('togglePaperSelection'));

  const appSrc = fs.readFileSync(path.resolve('src/App.jsx'), 'utf8');
  assert.ok(appSrc.includes('path="/library"'));
  assert.ok(appSrc.includes('path="/workspaces"'));
  assert.ok(appSrc.includes('path="/create"'));
});
