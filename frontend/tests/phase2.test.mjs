import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  formatFileSize,
  uploadSinglePdf,
  uploadMultiplePdfs,
  savePapersToWorkspaceLibrary,
} from '../src/utils/paperActions.js';

test('formatFileSize formats bytes, KB, and MB cleanly', () => {
  assert.equal(formatFileSize(512), '512 B');
  assert.equal(formatFileSize(2048), '2.0 KB');
  assert.equal(formatFileSize(1048576 * 2.5), '2.50 MB');
});

test('uploadSinglePdf uploads valid PDF and rejects non-PDF files', async () => {
  const nonPdf = await uploadSinglePdf({ name: 'notes.txt', size: 100 });
  assert.equal(nonPdf.ok, false);
  assert.match(nonPdf.error, /Only PDF files/i);

  let calledUrl = '';
  const mockFetch = async (url, opts) => {
    calledUrl = url;
    assert.equal(opts.method, 'POST');
    return {
      ok: true,
      json: async () => ({
        status: 'success',
        paper: { id: 'upload-1', title: 'Test Paper', markdown: '# Title' },
      }),
    };
  };

  const okRes = await uploadSinglePdf(
    new Blob(['%PDF-1.4'], { type: 'application/pdf' }),
    { topic: 'RAG', fetchFn: mockFetch }
  );
  // Blob has no .name in Node unless attached
  assert.equal(okRes.ok, false);

  const namedFile = Object.assign(new Blob(['%PDF-1.4'], { type: 'application/pdf' }), {
    name: 'paper.pdf',
  });
  const res = await uploadSinglePdf(namedFile, { topic: 'RAG', fetchFn: mockFetch });
  assert.equal(calledUrl, '/api/v1/paper/upload');
  assert.equal(res.ok, true);
  assert.equal(res.paper.id, 'upload-1');
  assert.equal(res.paper.markdown_content, '# Title');
});

test('uploadMultiplePdfs uploads sequentially and reports individual progress and failures', async () => {
  const files = [
    Object.assign(new Blob(['a']), { name: 'one.pdf' }),
    Object.assign(new Blob(['b']), { name: 'two.pdf' }),
    Object.assign(new Blob(['c']), { name: 'three.pdf' }),
  ];

  const statuses = [];
  let callCount = 0;
  const mockFetch = async () => {
    callCount += 1;
    if (callCount === 2) {
      return { ok: false, status: 500, text: async () => 'Corrupted PDF' };
    }
    return {
      ok: true,
      json: async () => ({ paper: { id: `up-${callCount}`, title: `Paper ${callCount}` } }),
    };
  };

  const summary = await uploadMultiplePdfs(files, {
    fetchFn: mockFetch,
    concurrency: 1,
    onFileStatus: (idx, update) => statuses.push({ idx, status: update.status, error: update.error }),
  });

  assert.equal(callCount, 3);
  assert.equal(summary.uploadedPapers.length, 2);
  assert.equal(summary.failedCount, 1);
  assert.deepEqual(
    statuses.map((s) => `${s.idx}:${s.status}`),
    ['0:uploading', '0:done', '1:uploading', '1:error', '2:uploading', '2:done']
  );
  assert.equal(statuses[3].error, 'Corrupted PDF');
});

test('savePapersToWorkspaceLibrary works without active workspace and never fakes success on API failure', async () => {
  const noWsCalls = [];
  const noWsFetch = async (url, opts) => {
    noWsCalls.push({ url, method: opts.method, body: JSON.parse(opts.body) });
    return {
      ok: true,
      json: async () => ({ id: 'p1', title: 'Paper 1', is_saved: true, workspace_ids: [] }),
    };
  };
  const noWs = await savePapersToWorkspaceLibrary([{ id: 'p1', title: 'Paper 1' }], null, {
    fetchFn: noWsFetch,
  });
  assert.equal(noWs.ok, true);
  assert.equal(noWs.addedCount, 1);
  assert.equal(noWsCalls[0].url, '/api/v1/library/papers');
  assert.equal(noWsCalls[0].body.is_saved, true);
  assert.equal(noWsCalls[0].body.workspace_id, undefined);

  const failingFetch = async () => ({ ok: false, status: 500, text: async () => 'DB error' });
  const apiErr = await savePapersToWorkspaceLibrary(
    [{ id: 'p1', title: 'Paper 1' }],
    { id: 'ws-1', title: 'Test WS', state_json: {} },
    { fetchFn: failingFetch }
  );
  assert.equal(apiErr.ok, false);
  assert.equal(apiErr.reason, 'api_error');

  const postedBodies = [];
  const okFetch = async (url, opts) => {
    assert.equal(url, '/api/v1/library/papers');
    assert.equal(opts.method, 'POST');
    const body = JSON.parse(opts.body);
    postedBodies.push(body);
    return {
      ok: true,
      json: async () => ({ id: body.id, title: body.title, is_saved: true, workspace_ids: ['ws-1'] }),
    };
  };

  const okRes = await savePapersToWorkspaceLibrary(
    [
      { id: 'p1', title: 'Paper 1' },
      { id: 'p1', title: 'Paper 1' }, // duplicate in batch
      { id: 'p2', title: 'Paper 2' },
    ],
    { id: 'ws-1', title: 'Test WS', state_json: {} },
    { fetchFn: okFetch }
  );
  assert.equal(okRes.ok, true);
  assert.equal(okRes.addedCount, 2);
  assert.equal(okRes.totalCount, 2);
  assert.equal(postedBodies.length, 2);
  assert.equal(postedBodies[0].workspace_id, 'ws-1');
});

test('PaperDetailModal, SelectionActionBar, and LiteratureResultsView expose Phase 2 contextual actions', () => {
  const detailSrc = fs.readFileSync(path.resolve('src/components/modals/PaperDetailModal.jsx'), 'utf8');
  assert.ok(detailSrc.includes('Ask Questions'));
  assert.ok(detailSrc.includes('Save to Library'));
  assert.ok(detailSrc.includes('Add to Analysis'));
  assert.ok(detailSrc.includes('addSelectedPaper'));

  const barSrc = fs.readFileSync(path.resolve('src/components/common/SelectionActionBar.jsx'), 'utf8');
  assert.ok(barSrc.includes('Chat with Selected'));
  assert.ok(barSrc.includes('Analyze Selected'));
  assert.ok(barSrc.includes('Save to Library'));
  assert.ok(barSrc.includes('Clear Selection'));

  const resultsSrc = fs.readFileSync(path.resolve('src/views/LiteratureResultsView.jsx'), 'utf8');
  assert.ok(resultsSrc.includes('togglePaperSelection'));
  assert.ok(resultsSrc.includes('SelectionActionBar'));
  assert.ok(resultsSrc.includes('visibleCount'));
  assert.ok(resultsSrc.includes('openPaperModal'));
});

test('uploadMultiplePdfs enforces bounded concurrency and supports retrying failed files', async () => {
  const files = [
    Object.assign(new Blob(['a']), { name: 'a.pdf' }),
    Object.assign(new Blob(['b']), { name: 'b.pdf' }),
    Object.assign(new Blob(['c']), { name: 'c.pdf' }),
    Object.assign(new Blob(['d']), { name: 'd.pdf' }),
  ];

  let inFlight = 0;
  let maxInFlight = 0;
  let attempt = 0;
  const mockFetch = async () => {
    inFlight += 1;
    maxInFlight = Math.max(maxInFlight, inFlight);
    await new Promise((r) => setTimeout(r, 10));
    attempt += 1;
    inFlight -= 1;
    if (attempt === 2) {
      return { ok: false, status: 500, text: async () => 'Transient error' };
    }
    return {
      ok: true,
      json: async () => ({ paper: { id: `p-${attempt}`, title: `Paper ${attempt}` } }),
    };
  };

  const firstPass = await uploadMultiplePdfs(files, { fetchFn: mockFetch, concurrency: 2 });
  assert.ok(maxInFlight <= 2, `Expected concurrency <= 2, got ${maxInFlight}`);
  assert.equal(firstPass.uploadedPapers.length, 3);
  assert.equal(firstPass.failedCount, 1);

  const failedFiles = firstPass.results.filter((r) => !r.ok).map((r) => r.file);
  const retryPass = await uploadMultiplePdfs(failedFiles, { fetchFn: mockFetch, concurrency: 2 });
  assert.equal(retryPass.uploadedPapers.length, 1);
  assert.equal(retryPass.failedCount, 0);
});

test('ImportPaperModal, CreateView, and ChatView expose retry, quick-import trigger, and multi-paper notice', () => {
  const modalSrc = fs.readFileSync(path.resolve('src/components/modals/ImportPaperModal.jsx'), 'utf8');
  assert.ok(modalSrc.includes('Retry Failed'));
  assert.ok(modalSrc.includes('handleRetryFile'));

  const createSrc = fs.readFileSync(path.resolve('src/views/CreateView.jsx'), 'utf8');
  assert.ok(createSrc.includes('openImportModal'));

  const chatCtxSrc = fs.readFileSync(path.resolve('src/components/chat/ContextChip.jsx'), 'utf8');
  assert.ok(chatCtxSrc.includes('multi-paper RAG not yet supported'));
});
