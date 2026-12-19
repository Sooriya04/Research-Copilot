import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  THREADS_MIGRATED_FLAG_KEY,
  fetchChatThreads,
  createRemoteChatThread,
  renameRemoteChatThread,
  deleteRemoteChatThread,
  fetchThreadMessages,
  collectLegacyChatThreads,
  migrateLegacyChatThreadsOnce,
} from '../src/utils/researchState.js';

function createMemoryStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    get length() {
      return store.size;
    },
    key: (idx) => Array.from(store.keys())[idx] ?? null,
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('fetchChatThreads builds global and workspace-scoped queries and throws on error', async () => {
  const calls = [];
  const mockFetch = async (url) => {
    calls.push(url);
    return {
      ok: true,
      json: async () => ({ threads: [{ id: 't1', title: 'Global' }], total: 1, limit: 5, offset: 0 }),
    };
  };

  const globalRes = await fetchChatThreads(null, { limit: 5, fetchFn: mockFetch });
  assert.equal(globalRes.threads.length, 1);
  assert.equal(calls[0], '/api/v1/chat/threads?limit=5&offset=0');

  await fetchChatThreads('ws-42', { limit: 20, offset: 10, fetchFn: mockFetch });
  assert.equal(calls[1], '/api/v1/chat/threads?limit=20&offset=10&workspace_id=ws-42');

  await assert.rejects(
    () =>
      fetchChatThreads(null, {
        fetchFn: async () => ({ ok: false, status: 500, text: async () => 'DB error' }),
      }),
    /DB error/
  );
});

test('create, rename, delete, and paginated fetchThreadMessages work against API contract', async () => {
  const requests = [];
  const mockFetch = async (url, opts = {}) => {
    requests.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
    if (url === '/api/v1/chat/threads' && opts.method === 'POST') {
      return { ok: true, json: async () => ({ id: 't-new', title: opts.body ? JSON.parse(opts.body).title : 'New Chat' }) };
    }
    if (url.startsWith('/api/v1/chat/threads/t-new') && opts.method === 'PATCH') {
      return { ok: true, json: async () => ({ id: 't-new', title: 'Renamed' }) };
    }
    if (url.startsWith('/api/v1/chat/threads/t-new') && opts.method === 'DELETE') {
      return { ok: true, json: async () => ({ status: 'deleted' }) };
    }
    if (url.includes('/messages')) {
      return {
        ok: true,
        json: async () => ({
          thread_id: 't-new',
          messages: [{ id: 10, role: 'user', content: 'Older' }],
          has_more: true,
          next_before_id: 10,
          limit: 50,
        }),
      };
    }
    return { ok: false, status: 404, text: async () => 'Not found' };
  };

  const created = await createRemoteChatThread({ workspaceId: 'ws-1', title: 'New Chat' }, { fetchFn: mockFetch });
  assert.equal(created.id, 't-new');

  const renamed = await renameRemoteChatThread('t-new', 'Renamed', { fetchFn: mockFetch });
  assert.equal(renamed.title, 'Renamed');

  const page = await fetchThreadMessages('t-new', { limit: 50, beforeId: 25, fetchFn: mockFetch });
  assert.equal(page.has_more, true);
  assert.equal(page.next_before_id, 10);
  assert.ok(requests[2].url.includes('before_id=25'));

  const deleted = await deleteRemoteChatThread('t-new', { fetchFn: mockFetch });
  assert.equal(deleted.status, 'deleted');
});

test('migrateLegacyChatThreadsOnce collects legacy threads, keeps localStorage backup, and sets flag only on success', async () => {
  const legacyThreads = [
    {
      id: 'thread-1',
      title: 'Legacy Thread',
      messages: [{ role: 'user', content: 'Hello' }],
    },
  ];
  const legacyHistory = [{ role: 'user', content: 'History fallback question' }];

  const storage = createMemoryStorage({
    rc_chat_threads_default: JSON.stringify(legacyThreads),
    rc_chat_history_ws_extra: JSON.stringify(legacyHistory),
  });

  const collected = collectLegacyChatThreads(storage);
  assert.equal(collected.length, 2);
  assert.equal(collected[0].id, 'thread-1');
  assert.equal(collected[0].workspace_id, null);
  assert.equal(collected[1].id, 'legacy-history-ws_extra');
  assert.equal(collected[1].workspace_id, 'ws_extra');

  // Failed import must NOT set rc_threads_migrated_v1
  await assert.rejects(
    () =>
      migrateLegacyChatThreadsOnce({
        storage,
        fetchFn: async () => ({ ok: false, status: 500, text: async () => 'Import failed' }),
      }),
    /Import failed/
  );
  assert.equal(storage.getItem(THREADS_MIGRATED_FLAG_KEY), null);

  // Successful import sets flag and preserves backup keys
  let postedBody = null;
  const res = await migrateLegacyChatThreadsOnce({
    storage,
    fetchFn: async (url, opts) => {
      assert.equal(url, '/api/v1/chat/threads/import');
      postedBody = JSON.parse(opts.body);
      return { ok: true, json: async () => ({ imported_count: 2, skipped_count: 0 }) };
    },
  });
  assert.equal(res.migrated, true);
  assert.equal(res.imported_count, 2);
  assert.equal(postedBody.threads.length, 2);
  assert.equal(storage.getItem(THREADS_MIGRATED_FLAG_KEY), 'true');
  assert.ok(storage.getItem('rc_chat_threads_default'), 'Backup localStorage key must remain intact');
  assert.ok(storage.getItem('rc_chat_history_ws_extra'), 'Backup history key must remain intact');

  // Second call is a no-op
  let calledAgain = false;
  const second = await migrateLegacyChatThreadsOnce({
    storage,
    fetchFn: async () => {
      calledAgain = true;
      return { ok: true, json: async () => ({}) };
    },
  });
  assert.equal(calledAgain, false);
  assert.equal(second.reason, 'already_migrated');
});

test('ChatView and OverviewView wire server-backed threads and avoid localStorage chat persistence', () => {
  const chatSrc = fs.readFileSync(path.resolve('src/views/ChatView.jsx'), 'utf8');
  assert.equal(chatSrc.includes('saveChatThreads'), false, 'ChatView must not call saveChatThreads');
  assert.equal(chatSrc.includes('loadChatThreads'), false, 'ChatView must not call loadChatThreads');
  assert.ok(chatSrc.includes('thread_id: targetThreadId'), 'ChatView must send thread_id in chat requests');
  assert.ok(chatSrc.includes('migrateLegacyChatThreadsOnce'), 'ChatView must trigger one-time migration');

  const overviewSrc = fs.readFileSync(path.resolve('src/views/OverviewView.jsx'), 'utf8');
  assert.ok(
    overviewSrc.includes('/api/v1/chat/threads?limit=5'),
    'OverviewView must fetch recent conversations from GET /api/v1/chat/threads?limit=5'
  );
});
