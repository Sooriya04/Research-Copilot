import React, { useState, useRef, useEffect } from 'react';
import { BookOpen, ChevronDown, Layers, X, AlertTriangle } from 'lucide-react';
import { MAX_SELECTED_PAPERS, getPaperIdentity } from '../../utils/researchState';

export default function ContextChip({
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  selectedPapers,
  primaryPaperId,
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSetPrimaryPaper,
  onDetachPrimaryPaper,
  onRemoveSelectedPaper,
}) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef(null);

  useEffect(() => {
    if (!open) return undefined;
    const handleOutside = (e) => {
      if (rootRef.current && !rootRef.current.contains(e.target)) {
        setOpen(false);
      }
    };
    const handleEsc = (e) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [open]);

  const hasMultipleSelected = Array.isArray(selectedPapers) && selectedPapers.length > 1;
  const label = activeReaderPaper
    ? activeReaderPaper.title
    : activeWorkspace
    ? activeWorkspace.title
    : 'Global Chat';
  const tag = hasMultipleSelected
    ? `${selectedPapers.length} selected`
    : activeReaderPaper
    ? 'Single paper'
    : activeWorkspace
    ? 'Workspace'
    : 'General';

  return (
    <div className="rc-chat-popover-anchor" ref={rootRef}>
      <div className="rc-chat-context-chip" role="group" aria-label="Active chat context">
        <button
          type="button"
          className="rc-chat-context-trigger"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          title={label}
        >
          {hasMultipleSelected ? (
            <Layers size={13} className="rc-chat-chip-icon" />
          ) : (
            <BookOpen size={13} className="rc-chat-chip-icon" />
          )}
          <span className="rc-chat-chip-label">{label}</span>
          <span className="rc-chat-chip-tag">{tag}</span>
          <ChevronDown size={13} className="rc-chat-chip-chevron" />
        </button>

        {activeReaderPaper && (
          <button
            type="button"
            className="rc-chat-chip-clear"
            onClick={onDetachPrimaryPaper}
            title="Clear active paper"
            aria-label="Clear active paper"
          >
            <X size={12} />
          </button>
        )}
      </div>

      {open && (
        <div className="rc-chat-popover rc-chat-context-popover" role="dialog" aria-label="Switch chat context">
          <div className="rc-chat-popover-section">
            <label className="rc-chat-popover-label" htmlFor="rc-chat-workspace-select">
              Workspace
            </label>
            <select
              id="rc-chat-workspace-select"
              className="rc-chat-select"
              value={activeWorkspace?.id || ''}
              onChange={(e) => {
                const id = e.target.value;
                if (id) onSelectWorkspace(id);
                else onDeactivateWorkspace();
              }}
            >
              <option value="">Global Chat</option>
              {(workspaces || []).map((ws) => (
                <option key={ws.id} value={ws.id}>
                  {ws.title}
                </option>
              ))}
            </select>
          </div>

          {hasMultipleSelected && (
            <div className="rc-chat-popover-section">
              <div className="rc-chat-popover-label">
                Selected papers ({selectedPapers.length}/{MAX_SELECTED_PAPERS})
              </div>
              <div className="rc-chat-selected-list">
                {selectedPapers.map((p) => {
                  const pId = getPaperIdentity(p);
                  const isPrimary = primaryPaperId && pId === primaryPaperId;
                  return (
                    <div
                      key={pId}
                      className={`rc-chat-selected-row ${isPrimary ? 'primary' : ''}`}
                    >
                      <button
                        type="button"
                        className="rc-chat-selected-title"
                        onClick={() => {
                          onSetPrimaryPaper(p);
                          setOpen(false);
                        }}
                        title="Use as primary grounding paper"
                      >
                        {p.title}
                      </button>
                      <button
                        type="button"
                        className="rc-chat-selected-remove"
                        onClick={() => onRemoveSelectedPaper(pId)}
                        aria-label={`Remove ${p.title}`}
                        title="Remove from selection"
                      >
                        <X size={12} />
                      </button>
                    </div>
                  );
                })}
              </div>
              <div className="rc-chat-rag-note">
                <AlertTriangle size={12} style={{ flexShrink: 0, marginTop: 1 }} />
                <span>
                  Grounded on primary paper; multi-paper RAG not yet supported by the backend.
                </span>
              </div>
            </div>
          )}

          {!hasMultipleSelected && activeReaderPaper && (
            <div className="rc-chat-popover-section">
              <div className="rc-chat-popover-meta">
                Active paper: <strong>{activeReaderPaper.title}</strong>
                {activeReaderPaper.year ? ` (${activeReaderPaper.year})` : ''}
              </div>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => {
                  onDetachPrimaryPaper();
                  setOpen(false);
                }}
                style={{ width: '100%', fontSize: 12 }}
              >
                Detach paper
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
