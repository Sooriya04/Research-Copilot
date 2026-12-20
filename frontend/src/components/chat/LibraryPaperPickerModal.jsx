import React, { useState, useEffect, useMemo } from 'react';
import { Search, X, Check, Loader2, BookOpen } from 'lucide-react';
import { fetchLibraryPapers, getPaperIdentity } from '../../utils/researchState';

export default function LibraryPaperPickerModal({
  isOpen,
  selectedPaperIds = [],
  onSelectPaper,
  onClose,
}) {
  const [papers, setPapers] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [query, setQuery] = useState('');

  useEffect(() => {
    if (!isOpen) return undefined;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    fetchLibraryPapers({ limit: 100, offset: 0, signal: controller.signal })
      .then((data) => {
        setPapers(Array.isArray(data?.papers) ? data.papers : []);
      })
      .catch((err) => {
        if (err?.name !== 'AbortError') {
          setError(err?.message || 'Failed to load library papers.');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [isOpen]);

  useEffect(() => {
    if (!isOpen) return undefined;
    const handleEsc = (e) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleEsc);
    return () => document.removeEventListener('keydown', handleEsc);
  }, [isOpen, onClose]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return papers;
    return papers.filter(
      (p) =>
        (p.title || '').toLowerCase().includes(q) ||
        (p.venue || '').toLowerCase().includes(q)
    );
  }, [papers, query]);

  if (!isOpen) return null;

  return (
    <div className="rc-chat-modal-backdrop" onClick={onClose}>
      <div
        className="rc-chat-modal"
        role="dialog"
        aria-label="Add paper from library"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="rc-chat-modal-head">
          <span>Add paper from library</span>
          <button
            type="button"
            className="rc-chat-icon-btn sm"
            onClick={onClose}
            aria-label="Close library picker"
          >
            <X size={14} />
          </button>
        </div>

        <div className="rc-chat-model-search" style={{ margin: '10px 14px 6px' }}>
          <Search size={13} className="rc-chat-model-search-icon" />
          <input
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter library papers…"
            autoFocus
            aria-label="Filter library papers"
          />
        </div>

        <div className="rc-chat-modal-list">
          {loading ? (
            <div className="rc-chat-thread-empty">
              <Loader2 size={14} className="animate-spin" />
              <span>Loading library…</span>
            </div>
          ) : error ? (
            <div className="rc-chat-thread-error">{error}</div>
          ) : filtered.length === 0 ? (
            <div className="rc-chat-thread-empty">No matching papers in your library.</div>
          ) : (
            filtered.map((p) => {
              const pId = getPaperIdentity(p);
              const isAdded = selectedPaperIds.includes(pId);
              return (
                <button
                  key={pId}
                  type="button"
                  className={`rc-chat-library-row ${isAdded ? 'selected' : ''}`}
                  onClick={() => {
                    onSelectPaper(p);
                    onClose();
                  }}
                >
                  <BookOpen size={14} className="rc-chat-chip-icon" />
                  <div className="rc-chat-library-meta">
                    <div className="rc-chat-library-title">{p.title}</div>
                    <div className="rc-chat-library-sub">
                      {p.year || 'n.d.'}{p.venue ? ` · ${p.venue}` : ''}
                    </div>
                  </div>
                  {isAdded && <Check size={14} className="rc-chat-model-check" />}
                </button>
              );
            })
          )}
        </div>
      </div>
    </div>
  );
}
