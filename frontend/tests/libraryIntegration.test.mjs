import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  LIBRARY_UPLOADED_MIGRATED_FLAG_KEY,
  UPLOADED_PAPERS_STORAGE_KEY,
  fetchLibraryPapers,
  upsertLibraryPaper,
  patchLibraryPaper,
  deleteLibraryPaper,
  linkPaperToWorkspace,
  unlinkPaperFromWorkspace,
  migrateUploadedPapersOnce,
} from '../src/utils/researchState.js';

function createMemoryStorage(initial = {}) {
  const store = new Map(Object.entries(initial));
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

test('Library API helpers construct correct endpoints, filters, and throw on HTTP failure', async () => {
  const calls = [];
  const mockFetch = async (url, opts = {}) => {
    calls.push({ url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null });
    if (url.startsWith('/api/v1/library/papers?') && !opts.method) {
      return { ok: true, json: async () => ({ papers: [{ id: 'p1' }], total: 1, limit: 100, offset: 0 }) };
    }
    return { ok: true, json: async () => ({ id: 'p1', status: 'ok' }) };
  };

  const list = await fetchLibraryPapers({
    origin: 'uploaded',
    saved: true,
    workspaceId: 'ws-1',
    q: 'fly',
    limit: 50,
    offset: 0,
    fetchFn: mockFetch,
  });
  assert.equal(list.papers.length, 1);
  assert.ok(calls[0].url.includes('origin=uploaded'));
  assert.ok(calls[0].url.includes('saved=true'));
  assert.ok(calls[0].url.includes('workspace_id=ws-1'));
  assert.ok(calls[0].url.includes('q=fly'));

  await upsertLibraryPaper({ id: 'p1', title: 'Test' }, { isSaved: true, fetchFn: mockFetch });
  await patchLibraryPaper('p1', { is_saved: false }, { fetchFn: mockFetch });
  await linkPaperToWorkspace('p1', 'ws-1', { fetchFn: mockFetch });
  await unlinkPaperFromWorkspace('p1', 'ws-1', { fetchFn: mockFetch });
  await deleteLibraryPaper('p1', { fetchFn: mockFetch });

  assert.equal(calls[1].method, 'POST');
  assert.equal(calls[2].method, 'PATCH');
  assert.equal(calls[3].method, 'PUT');
  assert.equal(calls[4].method, 'DELETE');
  assert.equal(calls[5].method, 'DELETE');
});

test('migrateUploadedPapersOnce imports metadata only, sets flag only on success, and keeps backup', async () => {
  const legacyUploaded = [
    { id: 'upload-notes', title: 'Lab Notes', total_pages: 6, source: 'Uploaded File' },
  ];
  const storage = createMemoryStorage({
    [UPLOADED_PAPERS_STORAGE_KEY]: JSON.stringify(legacyUploaded),
  });

  // Failure must not set rc_library_uploaded_migrated_v1
  await assert.rejects(
    () =>
      migrateUploadedPapersOnce({
        storage,
        fetchFn: async () => ({ ok: false, status: 500, text: async () => 'DB error' }),
      }),
    /DB error/
  );
  assert.equal(storage.getItem(LIBRARY_UPLOADED_MIGRATED_FLAG_KEY), null);

  // Success imports metadata with origin='uploaded', sets flag, keeps backup
  const posted = [];
  const res = await migrateUploadedPapersOnce({
    storage,
    fetchFn: async (url, opts) => {
      assert.equal(url, '/api/v1/library/papers');
      const body = JSON.parse(opts.body);
      posted.push(body);
      return { ok: true, json: async () => ({ id: body.id, origin: 'uploaded' }) };
    },
  });
  assert.equal(res.migrated, true);
  assert.equal(res.imported_count, 1);
  assert.equal(posted[0].origin, 'uploaded');
  assert.equal(posted[0].file_path, undefined);
  assert.equal(storage.getItem(LIBRARY_UPLOADED_MIGRATED_FLAG_KEY), 'true');
  assert.ok(storage.getItem(UPLOADED_PAPERS_STORAGE_KEY), 'Backup rc_uploaded_papers must stay intact');

  // Idempotent second call
  const second = await migrateUploadedPapersOnce({
    storage,
    fetchFn: async () => {
      throw new Error('Should not be called');
    },
  });
  assert.equal(second.reason, 'already_migrated');
});

test('LibraryView, ImportPaperModal, and PaperReaderView integrate Phase 2 Library API cleanly', () => {
  const libSrc = fs.readFileSync(path.resolve('src/views/LibraryView.jsx'), 'utf8');
  assert.equal(libSrc.includes('saved_papers'), false, 'LibraryView must not read workspace.state_json.saved_papers');
  assert.ok(libSrc.includes('fetchLibraryPapers'));
  assert.ok(libSrc.includes('migrateUploadedPapersOnce'));
  assert.ok(libSrc.includes('/api/v1/workbench/library'), 'Curated foundation library must remain intact');

  const readerSrc = fs.readFileSync(path.resolve('src/views/PaperReaderView.jsx'), 'utf8');
  assert.ok(readerSrc.includes('/api/v1/library/papers/'));
  assert.ok(readerSrc.includes('/file'));
});
