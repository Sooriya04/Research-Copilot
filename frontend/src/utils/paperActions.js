import { getPaperIdentity, upsertLibraryPaper } from './researchState.js';

export function formatFileSize(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value < 0) return '0 B';
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / (1024 * 1024)).toFixed(2)} MB`;
}

/**
 * Upload a single PDF via POST /api/v1/paper/upload.
 */
export async function uploadSinglePdf(file, { topic = null, fetchFn = fetch } = {}) {
  if (!file || !String(file.name || '').toLowerCase().endsWith('.pdf')) {
    return { ok: false, paper: null, error: 'Only PDF files are supported.' };
  }

  const formData = new FormData();
  formData.append('file', file);
  if (topic) {
    formData.append('topic', topic);
  }

  try {
    const res = await fetchFn('/api/v1/paper/upload', {
      method: 'POST',
      body: formData,
    });
    if (!res.ok) {
      const errText = await res.text();
      return { ok: false, paper: null, error: errText || `Upload failed (${res.status}).` };
    }
    const data = await res.json();
    if (!data?.paper) {
      return { ok: false, paper: null, error: 'Server returned an empty paper payload.' };
    }
    return {
      ok: true,
      ingest: data.ingest || null,
      paper: {
        ...data.paper,
        library_paper_id: data.library_paper_id || data.paper.library_paper_id || data.paper.id,
        markdown_content: data.paper.markdown_content || data.paper.markdown || '',
      },
      error: null,
    };
  } catch (err) {
    return { ok: false, paper: null, error: err?.message || 'Network error during upload.' };
  }
}

/**
 * Upload multiple PDFs with bounded concurrency using the single-file endpoint,
 * reporting per-file progress and individual failures.
 */
export async function uploadMultiplePdfs(
  files,
  { topic = null, onFileStatus, fetchFn = fetch, concurrency = 2 } = {}
) {
  const list = Array.from(files || []);
  const results = new Array(list.length);
  const limit = Math.max(1, Math.min(Number(concurrency) || 1, list.length || 1));
  let nextIndex = 0;

  async function worker() {
    while (nextIndex < list.length) {
      const i = nextIndex;
      nextIndex += 1;
      const file = list[i];
      if (typeof onFileStatus === 'function') {
        onFileStatus(i, { status: 'uploading', error: null });
      }
      const res = await uploadSinglePdf(file, { topic, fetchFn });
      if (typeof onFileStatus === 'function') {
        onFileStatus(i, {
          status: res.ok ? 'done' : 'error',
          error: res.error,
          paper: res.paper,
        });
      }
      results[i] = { file, ...res };
    }
  }

  await Promise.all(Array.from({ length: limit }, () => worker()));

  return {
    results,
    uploadedPapers: results.filter((r) => r && r.ok && r.paper).map((r) => r.paper),
    failedCount: results.filter((r) => r && !r.ok).length,
  };
}

/**
 * Persist papers into the global SQLite Library via POST /api/v1/library/papers (is_saved=true),
 * optionally linking them to activeWorkspace via WorkspacePaperModel.
 * Works WITH or WITHOUT an active workspace, and never fakes success on API failure.
 */
export async function savePapersToWorkspaceLibrary(
  papers,
  activeWorkspace = null,
  { fetchFn = fetch, storage = null } = {}
) {
  const toSave = (Array.isArray(papers) ? papers : [papers]).filter(Boolean);
  if (toSave.length === 0) {
    return { ok: false, reason: 'empty', message: 'No papers provided to save.' };
  }

  const savedPapers = [];
  const seenIds = new Set();

  try {
    for (const paper of toSave) {
      const id = getPaperIdentity(paper);
      if (id && seenIds.has(id)) continue;
      if (id) seenIds.add(id);

      const saved = await upsertLibraryPaper(paper, {
        workspaceId: activeWorkspace?.id || null,
        isSaved: true,
        origin: paper.origin || (String(paper.id || '').startsWith('upload-') ? 'uploaded' : 'imported'),
        fetchFn,
      });
      savedPapers.push(saved);
    }

    if (storage && activeWorkspace?.id) {
      try {
        const wsKey = `rc_ws_${activeWorkspace.id}_search_results`;
        const localExisting = JSON.parse(storage.getItem(wsKey) || '[]');
        const localMerged = Array.isArray(localExisting) ? [...localExisting] : [];
        for (const p of toSave) {
          const id = getPaperIdentity(p);
          if (id && !localMerged.some((lp) => getPaperIdentity(lp) === id)) {
            localMerged.push({
              id: p.id || id,
              title: p.title,
              authors: (p.authors || []).slice(0, 5),
              year: p.year || null,
              doi: p.doi || null,
              arxiv_id: p.arxiv_id || null,
              abstract: p.abstract ? String(p.abstract).slice(0, 300) : '',
              url: p.url || null,
              pdf_url: p.pdf_url || null,
              primary_source: p.primary_source || p.source || 'library',
              citation_count: p.citation_count || 0,
            });
          }
        }
        storage.setItem(wsKey, JSON.stringify(localMerged.slice(0, 30)));
      } catch {
        // Non-fatal local cache sync
      }
    }

    const addedCount = savedPapers.length;
    return {
      ok: true,
      addedCount,
      totalCount: savedPapers.length,
      papers: savedPapers,
      workspace: activeWorkspace || null,
      message: activeWorkspace?.title
        ? `Saved ${addedCount} ${addedCount === 1 ? 'paper' : 'papers'} to Library and "${activeWorkspace.title}".`
        : `Saved ${addedCount} ${addedCount === 1 ? 'paper' : 'papers'} to Library.`,
    };
  } catch (err) {
    const partialNote =
      savedPapers.length > 0 ? ` (${savedPapers.length} saved before failure)` : '';
    return {
      ok: false,
      reason: 'api_error',
      savedCount: savedPapers.length,
      message: `${err?.message || 'Failed to save papers to Library.'}${partialNote}`,
    };
  }
}
