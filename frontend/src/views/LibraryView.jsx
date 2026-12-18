import React, { useState, useEffect, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Library,
  Upload,
  Search,
  FileText,
  MessageSquare,
  FolderKanban,
  Info,
  Bookmark,
  Plus,
  ExternalLink,
  CheckCircle2,
  AlertCircle,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import SelectionActionBar from '../components/common/SelectionActionBar';
import {
  MAX_SELECTED_PAPERS,
  getPaperIdentity,
  getUploadedPapers,
} from '../utils/researchState';

const LIBRARY_TABS = [
  { key: 'uploaded', label: 'Uploaded Papers' },
  { key: 'saved', label: 'Saved Papers' },
  { key: 'collections', label: 'Collections' },
];

export default function LibraryView() {
  const navigate = useNavigate();
  const {
    workspaces,
    activeWorkspace,
    switchWorkspace,
    openWorkspaceModal,
    openImportModal,
    openPaperModal,
    setActiveReaderPaper,
    selectedPapers,
    togglePaperSelection,
    isPaperSelected,
    isImportModalOpen,
  } = useApp();

  const [activeTab, setActiveTab] = useState('saved'); // 'uploaded' | 'saved' | 'collections'
  const [searchTerm, setSearchTerm] = useState('');
  const [sourceFilter, setSourceFilter] = useState('all');
  const [uploadedPapers, setUploadedPapers] = useState(() =>
    getUploadedPapers(typeof localStorage !== 'undefined' ? localStorage : null)
  );
  const [curatedPapers, setCuratedPapers] = useState([]);
  const [curatedLoading, setCuratedLoading] = useState(false);
  const [curatedError, setCuratedError] = useState(null);
  const [notice, setNotice] = useState(null);

  // Refresh uploaded papers list whenever import modal closes
  useEffect(() => {
    if (!isImportModalOpen) {
      setUploadedPapers(
        getUploadedPapers(typeof localStorage !== 'undefined' ? localStorage : null)
      );
    }
  }, [isImportModalOpen]);

  // Fetch curated foundation library from GET /api/v1/workbench/library
  useEffect(() => {
    let mounted = true;
    setCuratedLoading(true);
    setCuratedError(null);
    fetch('/api/v1/workbench/library')
      .then((res) => {
        if (!res.ok) throw new Error(`Failed to load curated library (${res.status})`);
        return res.json();
      })
      .then((data) => {
        if (mounted) {
          setCuratedPapers(Array.isArray(data?.papers) ? data.papers : []);
        }
      })
      .catch((err) => {
        if (mounted) {
          setCuratedError(err?.message || 'Unable to load curated foundation library.');
        }
      })
      .finally(() => {
        if (mounted) setCuratedLoading(false);
      });
    return () => {
      mounted = false;
    };
  }, []);

  // Aggregate SQLite-persisted saved_papers from workspaces
  const workspaceSavedPapers = useMemo(() => {
    const list = [];
    const seen = new Set();
    for (const ws of workspaces || []) {
      const saved = Array.isArray(ws?.state_json?.saved_papers)
        ? ws.state_json.saved_papers
        : [];
      for (const p of saved) {
        const id = getPaperIdentity(p);
        if (!id || seen.has(id)) continue;
        seen.add(id);
        list.push({
          ...p,
          _collectionTitle: ws.title,
          _collectionId: ws.id,
        });
      }
    }
    return list;
  }, [workspaces]);

  const filterPaperList = (papers) => {
    const q = searchTerm.trim().toLowerCase();
    return (papers || []).filter((p) => {
      const src = String(p.primary_source || p.source || '').toLowerCase();
      if (sourceFilter !== 'all' && src !== sourceFilter.toLowerCase()) {
        return false;
      }
      if (!q) return true;
      const authorsStr = Array.isArray(p.authors)
        ? p.authors.map((a) => (typeof a === 'string' ? a : a?.name || '')).join(' ')
        : String(p.authors || '');
      return (
        String(p.title || '').toLowerCase().includes(q) ||
        authorsStr.toLowerCase().includes(q) ||
        src.includes(q)
      );
    });
  };

  const filteredUploaded = useMemo(
    () => filterPaperList(uploadedPapers),
    [uploadedPapers, searchTerm, sourceFilter]
  );

  const filteredSaved = useMemo(
    () => filterPaperList(workspaceSavedPapers),
    [workspaceSavedPapers, searchTerm, sourceFilter]
  );

  const filteredCurated = useMemo(
    () => filterPaperList(curatedPapers),
    [curatedPapers, searchTerm, sourceFilter]
  );

  const filteredCollections = useMemo(() => {
    const q = searchTerm.trim().toLowerCase();
    return (workspaces || []).filter((ws) => {
      if (!q) return true;
      return (
        String(ws.title || '').toLowerCase().includes(q) ||
        String(ws.description || '').toLowerCase().includes(q)
      );
    });
  }, [workspaces, searchTerm]);

  const availableSources = useMemo(() => {
    const set = new Set();
    [...uploadedPapers, ...workspaceSavedPapers, ...curatedPapers].forEach((p) => {
      const s = p.primary_source || p.source;
      if (s) set.add(s);
    });
    return Array.from(set);
  }, [uploadedPapers, workspaceSavedPapers, curatedPapers]);

  const showNotice = (msg) => {
    setNotice(msg);
    setTimeout(() => setNotice(null), 3500);
  };

  const renderPaperRow = (paper, idx, originBadge) => {
    const pId = getPaperIdentity(paper) || `lib-paper-${idx}`;
    const isSelected = isPaperSelected(paper);
    const atLimit = !isSelected && selectedPapers.length >= MAX_SELECTED_PAPERS;
    const authorsStr = Array.isArray(paper.authors)
      ? paper.authors.map((a) => (typeof a === 'string' ? a : a?.name || '')).filter(Boolean).join(', ')
      : String(paper.authors || '');

    return (
      <div
        key={`${originBadge}-${pId}`}
        style={{
          background: 'var(--bg-card)',
          border: `1px solid ${isSelected ? 'var(--accent-blue, #2563eb)' : 'var(--border-subtle)'}`,
          borderRadius: 'var(--radius-sm, 6px)',
          padding: '14px 16px',
          display: 'flex',
          flexDirection: 'column',
          gap: 6,
        }}
      >
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <input
              type="checkbox"
              checked={isSelected}
              disabled={atLimit}
              onChange={() => togglePaperSelection(paper)}
              aria-label={`Select ${paper.title}`}
              title={atLimit ? `Maximum ${MAX_SELECTED_PAPERS} papers can be selected` : 'Select paper'}
              style={{ width: 14, height: 14, accentColor: 'var(--accent-blue, #2563eb)', cursor: atLimit ? 'not-allowed' : 'pointer' }}
            />
            <span className="badge badge-neutral" style={{ fontSize: 10 }}>
              {paper.primary_source || paper.source || originBadge}
            </span>
            {paper.year && (
              <span className="badge badge-neutral" style={{ fontSize: 10 }}>
                {paper.year}
              </span>
            )}
            {paper._collectionTitle && (
              <span className="badge badge-blue" style={{ fontSize: 10 }}>
                {paper._collectionTitle}
              </span>
            )}
          </div>
          {paper.total_pages && (
            <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
              {paper.total_pages} pages
            </span>
          )}
        </div>

        <h3
          onClick={() => {
            setActiveReaderPaper(paper);
            navigate(`/pdf-inspector?paper=${encodeURIComponent(pId)}`);
          }}
          style={{ fontSize: 14, fontWeight: 700, margin: 0, color: 'var(--text-primary)', cursor: 'pointer', lineHeight: 1.35 }}
        >
          {paper.title || 'Untitled Paper'}
        </h3>

        {authorsStr && (
          <div style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
            {authorsStr}
          </div>
        )}

        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, paddingTop: 8, marginTop: 2, borderTop: '1px solid var(--border-subtle)' }}>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => {
                setActiveReaderPaper(paper);
                navigate(`/pdf-inspector?paper=${encodeURIComponent(pId)}`);
              }}
              style={{ fontSize: 11, padding: '4px 10px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
            >
              <FileText size={12} />
              <span>Open Reader</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => openPaperModal(paper)}
              style={{ fontSize: 11, padding: '4px 10px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
            >
              <Info size={12} />
              <span>Details</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => {
                setActiveReaderPaper(paper);
                navigate('/chat');
              }}
              style={{ fontSize: 11, padding: '4px 10px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
            >
              <MessageSquare size={12} />
              <span>Ask Questions</span>
            </button>
            <button
              type="button"
              className={`btn btn-sm ${isSelected ? 'btn-primary' : 'btn-secondary'}`}
              onClick={() => togglePaperSelection(paper)}
              disabled={atLimit}
              style={{ fontSize: 11, padding: '4px 10px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
            >
              <span>{isSelected ? 'Selected' : 'Add to Analysis'}</span>
            </button>
          </div>
          {paper.url && (
            <a
              href={paper.url}
              target="_blank"
              rel="noreferrer"
              className="btn btn-secondary btn-sm"
              style={{ fontSize: 11, padding: '4px 10px', display: 'inline-flex', alignItems: 'center', gap: 4 }}
            >
              <span>Source</span>
              <ExternalLink size={11} />
            </a>
          )}
        </div>
      </div>
    );
  };

  return (
    <div className="view-container" style={{ padding: '24px 32px', maxWidth: 1280, margin: '0 auto' }}>
      {/* Header */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12, marginBottom: 18, paddingBottom: 14, borderBottom: '1px solid var(--border-subtle)' }}>
        <div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Library size={18} style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <h1 style={{ fontSize: 19, fontWeight: 700, margin: 0, color: 'var(--text-primary)' }}>
              Research Library
            </h1>
          </div>
          <p style={{ fontSize: 12.5, color: 'var(--text-secondary)', margin: '4px 0 0' }}>
            Uploaded PDFs, saved discovery papers, curated foundation literature, and research collections.
          </p>
        </div>

        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={openImportModal}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12 }}
          >
            <Upload size={13} />
            <span>Import PDFs</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => openWorkspaceModal()}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12 }}
          >
            <Plus size={13} />
            <span>New Collection</span>
          </button>
        </div>
      </div>

      {notice && (
        <div style={{ padding: '8px 12px', marginBottom: 12, borderRadius: 'var(--radius-sm, 6px)', background: 'rgba(16, 185, 129, 0.12)', border: '1px solid rgba(16, 185, 129, 0.3)', color: 'var(--accent-emerald)', fontSize: 12, display: 'flex', alignItems: 'center', gap: 6 }}>
          <CheckCircle2 size={13} />
          <span>{notice}</span>
        </div>
      )}

      {/* Tabs + Search/Filter Bar */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 12, marginBottom: 16 }}>
        <div style={{ display: 'flex', gap: 6 }} role="tablist" aria-label="Library sections">
          {LIBRARY_TABS.map((tab) => {
            const count =
              tab.key === 'uploaded'
                ? uploadedPapers.length
                : tab.key === 'saved'
                ? workspaceSavedPapers.length + curatedPapers.length
                : (workspaces || []).length;
            const active = activeTab === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={active}
                className={`btn btn-sm ${active ? 'btn-primary' : 'btn-secondary'}`}
                onClick={() => setActiveTab(tab.key)}
                style={{ fontSize: 12 }}
              >
                {tab.label} ({count})
              </button>
            );
          })}
        </div>

        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, background: 'var(--bg-input)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm, 6px)', padding: '5px 10px' }}>
            <Search size={13} style={{ color: 'var(--text-muted)' }} />
            <input
              type="text"
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
              placeholder="Filter library..."
              style={{ border: 'none', outline: 'none', background: 'transparent', fontSize: 12, color: 'var(--text-primary)', width: 180 }}
            />
          </div>

          {activeTab !== 'collections' && availableSources.length > 0 && (
            <select
              value={sourceFilter}
              onChange={(e) => setSourceFilter(e.target.value)}
              aria-label="Filter by source"
              style={{
                padding: '6px 10px',
                fontSize: 12,
                borderRadius: 'var(--radius-sm, 6px)',
                border: '1px solid var(--border-subtle)',
                background: 'var(--bg-input)',
                color: 'var(--text-primary)',
              }}
            >
              <option value="all">All Sources</option>
              {availableSources.map((src) => (
                <option key={src} value={src}>
                  {src}
                </option>
              ))}
            </select>
          )}
        </div>
      </div>

      {/* Section 1: Uploaded Papers */}
      {activeTab === 'uploaded' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
            Note: Uploaded PDFs are indexed per session via <code>/api/v1/paper/upload</code> and tracked in browser storage.
          </div>
          {filteredUploaded.length > 0 ? (
            filteredUploaded.map((paper, idx) => renderPaperRow(paper, idx, 'Uploaded'))
          ) : (
            <div style={{ padding: '36px 20px', textAlign: 'center', background: 'var(--bg-card)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm, 6px)', color: 'var(--text-muted)', fontSize: 12.5 }}>
              No uploaded PDFs yet. Use <strong>Import PDFs</strong> to add local research papers.
            </div>
          )}
        </div>
      )}

      {/* Section 2: Saved Papers & Curated Foundation Library */}
      {activeTab === 'saved' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 10 }}>
              <h2 style={{ fontSize: 13.5, fontWeight: 700, margin: 0, color: 'var(--text-primary)', display: 'flex', alignItems: 'center', gap: 6 }}>
                <Bookmark size={14} style={{ color: 'var(--accent-blue, #2563eb)' }} />
                <span>Saved to Workspaces ({filteredSaved.length})</span>
              </h2>
            </div>

            {filteredSaved.length > 0 ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {filteredSaved.map((paper, idx) => renderPaperRow(paper, idx, 'Saved'))}
              </div>
            ) : (
              <div style={{ padding: '24px 16px', textAlign: 'center', background: 'var(--bg-card)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm, 6px)', color: 'var(--text-muted)', fontSize: 12.5 }}>
                No papers saved to workspaces yet. Select an active workspace and save papers from Discover or Paper Details.
              </div>
            )}
          </div>

          <div>
            <h2 style={{ fontSize: 13.5, fontWeight: 700, margin: '0 0 10px', color: 'var(--text-primary)' }}>
              Curated Foundation Library ({filteredCurated.length})
            </h2>
            {curatedError && (
              <div style={{ padding: '10px 14px', borderRadius: 6, background: 'rgba(244, 63, 94, 0.1)', border: '1px solid rgba(244, 63, 94, 0.3)', color: 'var(--accent-rose)', fontSize: 12, display: 'flex', alignItems: 'center', gap: 6 }}>
                <AlertCircle size={13} />
                <span>{curatedError}</span>
              </div>
            )}
            {curatedLoading ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', padding: 12 }}>Loading curated library...</div>
            ) : filteredCurated.length > 0 ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                {filteredCurated.map((paper, idx) => renderPaperRow(paper, idx, 'Curated'))}
              </div>
            ) : !curatedError ? (
              <div style={{ padding: '20px 16px', textAlign: 'center', background: 'var(--bg-card)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm, 6px)', color: 'var(--text-muted)', fontSize: 12 }}>
                No curated papers match your filter.
              </div>
            ) : null}
          </div>
        </div>
      )}

      {/* Section 3: Collections (Workspaces) */}
      {activeTab === 'collections' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
            <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>
              Workspaces act as persistent research collections.
            </span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => navigate('/workspaces')}
              style={{ fontSize: 11.5 }}
            >
              Manage All Workspaces
            </button>
          </div>

          {filteredCollections.length > 0 ? (
            filteredCollections.map((ws) => {
              const isActive = activeWorkspace?.id === ws.id;
              const savedCount = Array.isArray(ws?.state_json?.saved_papers)
                ? ws.state_json.saved_papers.length
                : 0;
              return (
                <div
                  key={ws.id}
                  style={{
                    padding: '14px 16px',
                    background: 'var(--bg-card)',
                    border: `1px solid ${isActive ? 'var(--accent-blue, #2563eb)' : 'var(--border-subtle)'}`,
                    borderRadius: 'var(--radius-sm, 6px)',
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    flexWrap: 'wrap',
                    gap: 12,
                  }}
                >
                  <div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <FolderKanban size={14} style={{ color: isActive ? 'var(--accent-blue, #2563eb)' : 'var(--text-muted)' }} />
                      <span style={{ fontSize: 14, fontWeight: 700, color: 'var(--text-primary)' }}>
                        {ws.title}
                      </span>
                      {isActive && <span className="badge badge-emerald" style={{ fontSize: 10 }}>Active</span>}
                      <span className="badge badge-neutral" style={{ fontSize: 10 }}>
                        {savedCount} saved
                      </span>
                    </div>
                    {ws.description && (
                      <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 4 }}>
                        {ws.description}
                      </div>
                    )}
                  </div>

                  <div style={{ display: 'flex', gap: 8 }}>
                    {!isActive && (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        onClick={() => {
                          switchWorkspace(ws.id);
                          showNotice(`Activated collection "${ws.title}"`);
                        }}
                        style={{ fontSize: 11.5 }}
                      >
                        Activate
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => {
                        switchWorkspace(ws.id);
                        navigate('/workspaces');
                      }}
                      style={{ fontSize: 11.5 }}
                    >
                      Open Workspace
                    </button>
                  </div>
                </div>
              );
            })
          ) : (
            <div style={{ padding: '32px 20px', textAlign: 'center', background: 'var(--bg-card)', border: '1px solid var(--border-subtle)', borderRadius: 'var(--radius-sm, 6px)', color: 'var(--text-muted)', fontSize: 12.5 }}>
              No collections yet. Create a workspace to organize saved papers and research memories.
            </div>
          )}
        </div>
      )}

      <SelectionActionBar onFeedback={showNotice} />
    </div>
  );
}
