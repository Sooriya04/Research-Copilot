import React, { useState, useRef, useEffect } from 'react';
import { BookOpen, ChevronDown, Layers, Library, X, Check, AlertTriangle } from 'lucide-react';
import { MAX_SELECTED_PAPERS, getPaperIdentity } from '../../utils/researchState';

export default function ContextChip({
  scopeMode = 'single',
  paperIds = [],
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  selectedPapers = [],
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSelectScopeMode,
  onTogglePaperId,
  onClearScope,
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

  const count = Array.isArray(paperIds) ? paperIds.length : 0;
  let label = activeWorkspace ? activeWorkspace.title : 'Global Chat';
  let badge = null;

  if (scopeMode === 'library') {
    label = 'Whole library';
  } else if (scopeMode === 'selected' && count > 0) {
    const firstPaper =
      selectedPapers.find((p) => getPaperIdentity(p) === paperIds[0]) || activeReaderPaper;
    label = firstPaper?.title || 'Selected papers';
    if (count > 1) badge = `${count}`;
  } else if (activeReaderPaper) {
    label = activeReaderPaper.title;
  }

  const hasClearableScope =
    scopeMode === 'library' || count > 0 || Boolean(activeReaderPaper);

  const renderIcon = () => {
    if (scopeMode === 'library') return <Library size={13} className="rc-chat-chip-icon" />;
    if (scopeMode === 'selected' && count > 1) {
      return <Layers size={13} className="rc-chat-chip-icon" />;
    }
    return <BookOpen size={13} className="rc-chat-chip-icon" />;
  };

  return (
    <div className="rc-chat-popover-anchor" ref={rootRef}>
      <div className="rc-chat-context-chip" role="group" aria-label="Active chat scope">
        <button
          type="button"
          className="rc-chat-context-trigger"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          title={label}
        >
          {renderIcon()}
          <span className="rc-chat-chip-label">{label}</span>
          {badge && <span className="rc-chat-chip-count">{badge}</span>}
          <ChevronDown size={13} className="rc-chat-chip-chevron" />
        </button>

        {hasClearableScope && (
          <button
            type="button"
            className="rc-chat-chip-clear"
            onClick={onClearScope}
            title="Clear scope"
            aria-label="Clear scope"
          >
            <X size={12} />
          </button>
        )}
      </div>

      {open && (
        <div className="rc-chat-popover rc-chat-context-popover" role="dialog" aria-label="Chat scope">
          <div className="rc-chat-popover-section">
            <div className="rc-chat-popover-label">Scope</div>
            <div className="rc-chat-scope-options" role="radiogroup" aria-label="Scope options">
              <button
                type="button"
                role="radio"
                aria-checked={scopeMode === 'single'}
                className={`rc-chat-scope-option ${scopeMode === 'single' ? 'active' : ''}`}
                onClick={() => {
                  onSelectScopeMode('single');
                  if (selectedPapers.length <= 1) setOpen(false);
                }}
              >
                <BookOpen size={13} />
                <span>This paper</span>
                {scopeMode === 'single' && <Check size={13} className="rc-chat-scope-check" />}
              </button>

              <button
                type="button"
                role="radio"
                aria-checked={scopeMode === 'selected'}
                className={`rc-chat-scope-option ${scopeMode === 'selected' ? 'active' : ''}`}
                onClick={() => onSelectScopeMode('selected')}
              >
                <Layers size={13} />
                <span>Selected papers ({count}/{MAX_SELECTED_PAPERS})</span>
                {scopeMode === 'selected' && <Check size={13} className="rc-chat-scope-check" />}
              </button>

              <button
                type="button"
                role="radio"
                aria-checked={scopeMode === 'library'}
                className={`rc-chat-scope-option ${scopeMode === 'library' ? 'active' : ''}`}
                onClick={() => {
                  onSelectScopeMode('library');
                  setOpen(false);
                }}
              >
                <Library size={13} />
                <span>Whole library</span>
                {scopeMode === 'library' && <Check size={13} className="rc-chat-scope-check" />}
              </button>
            </div>
          </div>

          {scopeMode === 'selected' && (
            <div className="rc-chat-popover-section">
              <div className="rc-chat-popover-label">
                Papers ({count}/{MAX_SELECTED_PAPERS})
              </div>
              {selectedPapers.length === 0 ? (
                <div className="rc-chat-popover-meta">
                  No papers selected yet. Use + in the composer to add from your library.
                </div>
              ) : (
                <div className="rc-chat-selected-list">
                  {selectedPapers.map((p) => {
                    const pId = getPaperIdentity(p);
                    const checked = paperIds.includes(pId);
                    const atLimit = !checked && paperIds.length >= MAX_SELECTED_PAPERS;
                    return (
                      <label
                        key={pId}
                        className={`rc-chat-selected-row ${checked ? 'primary' : ''}`}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          disabled={atLimit}
                          onChange={() => onTogglePaperId(pId, p)}
                        />
                        <span className="rc-chat-selected-title" title={p.title}>
                          {p.title}
                        </span>
                      </label>
                    );
                  })}
                </div>
              )}
              {count > 1 && (
                <div className="rc-chat-rag-note">
                  <AlertTriangle size={12} style={{ flexShrink: 0, marginTop: 1 }} />
                  <span>
                    Grounded on primary paper; multi-paper RAG not yet supported by the backend.
                  </span>
                </div>
              )}
            </div>
          )}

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
        </div>
      )}
    </div>
  );
}
