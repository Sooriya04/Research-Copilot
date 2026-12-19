import { getPaperIdentity } from './researchState.js';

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
      paper: {
        ...data.paper,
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
 * Persist papers into the active workspace's SQLite state_json via PATCH /api/v1/workbench/workspaces/{id}.
 * Never fakes success when no active workspace exists or when the API request fails.
 */
export async function savePapersToWorkspaceLibrary(
  papers,
  activeWorkspace,
  { fetchFn = fetch, storage = null } = {}
) {
  const toSave = (Array.isArray(papers) ? papers : [papers]).filter(Boolean);
  if (toSave.length === 0) {
    return { ok: false, reason: 'empty', message: 'No papers provided to save.' };
  }
  if (!activeWorkspace?.id) {
    return {
      ok: false,
      reason: 'no_workspace',
      message: 'Select an active workspace to save papers to your Library.',
    };
  }

  const existingSaved = Array.isArray(activeWorkspace.state_json?.saved_papers)
    ? activeWorkspace.state_json.saved_papers
    : [];
  const merged = [...existingSaved];
  let addedCount = 0;

  for (const paper of toSave) {
    const id = getPaperIdentity(paper);
    if (id && !merged.some((p) => getPaperIdentity(p) === id)) {
      merged.push({
        id: paper.id || id,
        title: paper.title,
        authors: (paper.authors || []).slice(0, 8),
        year: paper.year || null,
        doi: paper.doi || null,
        arxiv_id: paper.arxiv_id || null,
        abstract: paper.abstract ? String(paper.abstract).slice(0, 600) : '',
        url: paper.url || null,
        pdf_url: paper.pdf_url || null,
        primary_source: paper.primary_source || paper.source || 'library',
        citation_count: paper.citation_count || 0,
      });
      addedCount += 1;
    }
  }

  try {
    const res = await fetchFn(`/api/v1/workbench/workspaces/${activeWorkspace.id}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ state_json: { saved_papers: merged } }),
    });

    if (!res.ok) {
      const errText = await res.text();
      return {
        ok: false,
        reason: 'api_error',
        message: errText || `Failed to save papers (${res.status}).`,
      };
    }

    const updatedWorkspace = await res.json();
    if (storage) {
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

    return {
      ok: true,
      addedCount,
      totalCount: merged.length,
      workspace: updatedWorkspace,
      message:
        addedCount > 0
          ? `Saved ${addedCount} ${addedCount === 1 ? 'paper' : 'papers'} to "${activeWorkspace.title}".`
          : `Already saved in "${activeWorkspace.title}".`,
    };
  } catch (err) {
    return {
      ok: false,
      reason: 'network_error',
      message: err?.message || 'Network error while saving papers.',
    };
  }
}
