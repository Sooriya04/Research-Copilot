import React, { useState, useRef } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  X,
  Upload,
  FileText,
  Link2,
  Trash2,
  CheckCircle2,
  AlertCircle,
  Loader2,
  ArrowRight,
  RefreshCw,
} from 'lucide-react';
import { useApp } from '../../context/AppContext';
import { formatFileSize, uploadSinglePdf, uploadMultiplePdfs } from '../../utils/paperActions';
import { upsertLibraryPaper } from '../../utils/researchState';

export default function ImportPaperModal({ isOpen, onClose, onImported }) {
  const navigate = useNavigate();
  const { activeWorkspace, setActiveReaderPaper } = useApp();

  const [tab, setTab] = useState('pdf'); // 'pdf' | 'url'
  const [files, setFiles] = useState([]); // [{ file, status, error, paper }]
  const [isDragging, setIsDragging] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [progressIndex, setProgressIndex] = useState(0);

  const [importIdentifier, setImportIdentifier] = useState('');
  const [urlError, setUrlError] = useState(null);
  const [importedPapers, setImportedPapers] = useState([]);

  const fileInputRef = useRef(null);

  if (!isOpen) return null;

  const appendFiles = (fileList) => {
    const incoming = Array.from(fileList || []).filter((f) =>
      String(f.name || '').toLowerCase().endsWith('.pdf')
    );
    if (incoming.length === 0) return;

    setFiles((prev) => {
      const existingKeys = new Set(prev.map((item) => `${item.file.name}:${item.file.size}`));
      const next = [...prev];
      for (const file of incoming) {
        const key = `${file.name}:${file.size}`;
        if (!existingKeys.has(key)) {
          next.push({ file, status: 'pending', error: null, paper: null });
          existingKeys.add(key);
        }
      }
      return next;
    });
  };

  const removeFileAt = (idx) => {
    if (uploading) return;
    setFiles((prev) => prev.filter((_, i) => i !== idx));
  };

  const handleDrop = (e) => {
    e.preventDefault();
    setIsDragging(false);
    if (uploading) return;
    appendFiles(e.dataTransfer?.files);
  };

  const handleUploadAll = async () => {
    const pendingIndices = files
      .map((item, idx) => (item.status === 'pending' || item.status === 'error' ? idx : -1))
      .filter((idx) => idx !== -1);
    if (pendingIndices.length === 0 || uploading) return;

    setUploading(true);
    setProgressIndex(0);

    let completed = 0;
    const { uploadedPapers } = await uploadMultiplePdfs(
      pendingIndices.map((idx) => files[idx].file),
      {
        topic: activeWorkspace?.title || null,
        concurrency: 2,
        onFileStatus: (localIdx, update) => {
          const targetIdx = pendingIndices[localIdx];
          if (update.status === 'done' || update.status === 'error') {
            completed += 1;
            setProgressIndex(completed);
          }
          setFiles((prev) =>
            prev.map((item, i) => (i === targetIdx ? { ...item, ...update } : item))
          );
        },
      }
    );

    setUploading(false);
    if (uploadedPapers.length > 0) {
      const normalized = uploadedPapers.map((p) => ({
        ...p,
        id: p.library_paper_id || p.id,
      }));
      setImportedPapers((prev) => [...prev, ...normalized]);
      setActiveReaderPaper(normalized[normalized.length - 1]);
      if (typeof onImported === 'function') {
        onImported(normalized);
      }
    }
  };

  const handleRetryFile = async (idx) => {
    const item = files[idx];
    if (!item || uploading) return;
    setUploading(true);
    setFiles((prev) =>
      prev.map((entry, i) => (i === idx ? { ...entry, status: 'uploading', error: null } : entry))
    );
    const res = await uploadSinglePdf(item.file, { topic: activeWorkspace?.title || null });
    setFiles((prev) =>
      prev.map((entry, i) =>
        i === idx
          ? { ...entry, status: res.ok ? 'done' : 'error', error: res.error, paper: res.paper }
          : entry
      )
    );
    setUploading(false);
    if (res.ok && res.paper) {
      const normalized = {
        ...res.paper,
        id: res.paper.library_paper_id || res.paper.id,
      };
      setImportedPapers((prev) => [...prev, normalized]);
      setActiveReaderPaper(normalized);
      if (typeof onImported === 'function') {
        onImported([normalized]);
      }
    }
  };

  const handleImportUrl = async (e) => {
    e.preventDefault();
    const identifier = importIdentifier.trim();
    if (!identifier || uploading) return;

    setUploading(true);
    setUrlError(null);

    try {
      const res = await fetch('/api/v1/paper/import-url', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          identifier,
          topic: activeWorkspace?.title || null,
        }),
      });
      if (!res.ok) {
        const errText = await res.text();
        throw new Error(errText || `Import failed (${res.status}).`);
      }
      const data = await res.json();
      if (!data?.paper) {
        throw new Error('Server returned an empty paper payload.');
      }
      let persistedPaper = data.paper;
      try {
        const upserted = await upsertLibraryPaper(data.paper, {
          workspaceId: activeWorkspace?.id || null,
          origin: 'imported',
        });
        persistedPaper = { ...data.paper, ...upserted, id: upserted.id || data.paper.id };
      } catch {
        // Non-fatal if library upsert fails; still open imported paper
      }
      setImportedPapers((prev) => [...prev, persistedPaper]);
      setActiveReaderPaper(persistedPaper);
      setImportIdentifier('');
      if (typeof onImported === 'function') {
        onImported([persistedPaper]);
      }
    } catch (err) {
      setUrlError(err?.message || 'Failed to import paper URL.');
    } finally {
      setUploading(false);
    }
  };

  const handleOpenLastInReader = () => {
    if (importedPapers.length > 0) {
      const last = importedPapers[importedPapers.length - 1];
      const pid = last.library_paper_id || last.id || '';
      setActiveReaderPaper(last);
      onClose();
      navigate(pid ? `/pdf-inspector?paper=${encodeURIComponent(pid)}` : '/pdf-inspector');
    }
  };

  return (
    <div
      className="modal-overlay"
      id="import-paper-modal-overlay"
      style={{ display: 'flex', alignItems: 'center', justifyContent: 'center' }}
      onClick={(e) => {
        if (e.target.id === 'import-paper-modal-overlay' && !uploading) {
          onClose();
        }
      }}
    >
      <div
        className="cmd-palette-card"
        style={{
          width: 600,
          maxWidth: '92vw',
          maxHeight: '86vh',
          overflowY: 'auto',
          padding: '22px 24px',
          borderRadius: 'var(--radius-lg, 12px)',
        }}
      >
        {/* Header */}
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 14 }}>
          <div>
            <h2 style={{ fontSize: 16, fontWeight: 700, margin: 0, color: 'var(--text-primary)' }}>
              Import Papers
            </h2>
            <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '2px 0 0' }}>
              Upload one or more PDFs, or import by arXiv ID, DOI, or URL.
            </p>
          </div>
          <button
            type="button"
            className="header-icon-btn"
            onClick={() => !uploading && onClose()}
            aria-label="Close import modal"
          >
            <X size={16} />
          </button>
        </div>

        {/* Mode Tabs */}
        <div style={{ display: 'flex', gap: 6, marginBottom: 14, borderBottom: '1px solid var(--border-subtle)', paddingBottom: 10 }}>
          <button
            type="button"
            className={`btn btn-sm ${tab === 'pdf' ? 'btn-primary' : 'btn-secondary'}`}
            onClick={() => setTab('pdf')}
            disabled={uploading}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12 }}
          >
            <Upload size={13} />
            <span>PDF Files</span>
          </button>
          <button
            type="button"
            className={`btn btn-sm ${tab === 'url' ? 'btn-primary' : 'btn-secondary'}`}
            onClick={() => setTab('url')}
            disabled={uploading}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12 }}
          >
            <Link2 size={13} />
            <span>arXiv / DOI / URL</span>
          </button>
        </div>

        {tab === 'pdf' ? (
          <div>
            {/* Dropzone */}
            <div
              onDragOver={(e) => {
                e.preventDefault();
                setIsDragging(true);
              }}
              onDragLeave={() => setIsDragging(false)}
              onDrop={handleDrop}
              onClick={() => !uploading && fileInputRef.current?.click()}
              style={{
                border: `1.5px dashed ${isDragging ? 'var(--accent-blue)' : 'var(--border-hover)'}`,
                background: isDragging ? 'var(--bg-accent-subtle)' : 'var(--bg-subtle)',
                borderRadius: 'var(--radius-md, 8px)',
                padding: '22px 16px',
                textAlign: 'center',
                cursor: uploading ? 'not-allowed' : 'pointer',
                marginBottom: 14,
              }}
            >
              <Upload size={20} style={{ color: 'var(--accent-blue)', marginBottom: 6 }} />
              <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--text-primary)' }}>
                Drop PDF files here or click to browse
              </div>
              <div style={{ fontSize: 11.5, color: 'var(--text-muted)', marginTop: 3 }}>
                Supports single or multiple PDF files (uploaded sequentially, max 50 MB each)
              </div>
              <input
                ref={fileInputRef}
                type="file"
                accept="application/pdf"
                multiple
                style={{ display: 'none' }}
                onChange={(e) => {
                  appendFiles(e.target.files);
                  e.target.value = '';
                }}
              />
            </div>

            {/* Selected Files List */}
            {files.length > 0 && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 14 }}>
                {files.map((item, idx) => (
                  <div
                    key={`${item.file.name}-${item.file.size}`}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      padding: '8px 12px',
                      borderRadius: 'var(--radius-sm, 6px)',
                      border: '1px solid var(--border-subtle)',
                      background: 'var(--bg-card)',
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0, flex: 1 }}>
                      <FileText size={14} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div style={{ fontSize: 12.5, fontWeight: 600, color: 'var(--text-primary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {item.file.name}
                        </div>
                        <div style={{ fontSize: 11, color: item.error ? 'var(--accent-rose)' : 'var(--text-muted)' }}>
                          {formatFileSize(item.file.size)}
                          {item.error ? ` • ${item.error}` : ''}
                        </div>
                      </div>
                    </div>

                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
                      {item.status === 'uploading' && (
                        <Loader2 size={14} className="animate-spin" style={{ color: 'var(--accent-blue)' }} />
                      )}
                      {item.status === 'done' && (
                        <CheckCircle2 size={14} style={{ color: 'var(--accent-emerald)' }} />
                      )}
                      {item.status === 'error' && (
                        <>
                          <AlertCircle size={14} style={{ color: 'var(--accent-rose)' }} />
                          {!uploading && (
                            <button
                              type="button"
                              onClick={() => handleRetryFile(idx)}
                              title="Retry upload"
                              aria-label={`Retry ${item.file.name}`}
                              style={{ background: 'none', border: 'none', color: 'var(--accent-blue)', cursor: 'pointer', padding: 2 }}
                            >
                              <RefreshCw size={13} />
                            </button>
                          )}
                        </>
                      )}
                      {item.status === 'pending' && !uploading && (
                        <button
                          type="button"
                          onClick={() => removeFileAt(idx)}
                          title="Remove file"
                          aria-label={`Remove ${item.file.name}`}
                          style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 2 }}
                        >
                          <Trash2 size={13} />
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}

            {uploading && (
              <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginBottom: 12 }}>
                Uploading {progressIndex} of {files.length}...
              </div>
            )}

            {importedPapers.length > 0 && (
              <div style={{ fontSize: 12, color: 'var(--accent-emerald)', marginBottom: 10 }}>
                Successfully imported {importedPapers.length} {importedPapers.length === 1 ? 'paper' : 'papers'}.
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              {files.some((f) => f.status === 'error') && !uploading && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={handleUploadAll}
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
                >
                  <RefreshCw size={13} />
                  <span>Retry Failed</span>
                </button>
              )}
              {importedPapers.length > 0 && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={handleOpenLastInReader}
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
                >
                  <span>Open in Reader</span>
                  <ArrowRight size={13} />
                </button>
              )}
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={handleUploadAll}
                disabled={files.filter((f) => f.status === 'pending' || f.status === 'error').length === 0 || uploading}
                style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              >
                {uploading ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />}
                <span>{uploading ? 'Uploading...' : `Import ${files.filter((f) => f.status === 'pending' || f.status === 'error').length || ''} PDF${files.filter((f) => f.status === 'pending' || f.status === 'error').length === 1 ? '' : 's'}`}</span>
              </button>
            </div>
          </div>
        ) : (
          <form onSubmit={handleImportUrl}>
            <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 6 }}>
              arXiv ID, DOI, or Direct PDF URL
            </label>
            <input
              type="text"
              value={importIdentifier}
              onChange={(e) => setImportIdentifier(e.target.value)}
              placeholder="e.g. 2312.00752, 10.48550/arXiv.1706.03762, or https://arxiv.org/pdf/..."
              disabled={uploading}
              style={{
                width: '100%',
                padding: '9px 12px',
                borderRadius: 'var(--radius-sm, 6px)',
                border: '1px solid var(--border-subtle)',
                background: 'var(--bg-input)',
                color: 'var(--text-primary)',
                fontSize: 13,
                marginBottom: 12,
              }}
            />

            {urlError && (
              <div style={{ fontSize: 12, color: 'var(--accent-rose)', marginBottom: 10 }}>
                {urlError}
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              {importedPapers.length > 0 && (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  onClick={handleOpenLastInReader}
                  style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}
                >
                  <span>Open in Reader</span>
                  <ArrowRight size={13} />
                </button>
              )}
              <button
                type="submit"
                className="btn btn-primary btn-sm"
                disabled={!importIdentifier.trim() || uploading}
                style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}
              >
                {uploading ? <Loader2 size={13} className="animate-spin" /> : <Link2 size={13} />}
                <span>{uploading ? 'Importing...' : 'Import Paper'}</span>
              </button>
            </div>
          </form>
        )}
      </div>
    </div>
  );
}
