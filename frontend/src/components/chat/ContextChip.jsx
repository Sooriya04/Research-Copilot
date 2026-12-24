import React, { useState, useRef, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { BookOpen, ChevronDown, Layers, Library, X, Check } from 'lucide-react';
import { MAX_SELECTED_PAPERS, getPaperIdentity } from '../../utils/researchState';
import { isAbstractEvidence, isDiscoveryPaperId } from './citationHelpers';
import { resolvePaper } from './streamClient';
import { getScopeChipIngestSummary } from './ingestStatus';
import PaperStatusBadge from './PaperStatusBadge';

export default function ContextChip({
  scopeMode = 'single',
  paperIds = [],
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  selectedPapers = [],
  paperStatesMap = {},
  ingestStatusMap = null,
  openScopeSignal = 0,
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSelectScopeMode,
  onTogglePaperId,
  onClearScope,
  onReadPaper,
  onRetryPaper,
  onCancelIngest,
  onUploadPdfClick,
}) {
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [unresolvedMap, setUnresolvedMap] = useState({});
  const rootRef = useRef(null);

  useEffect(() => {
    if (openScopeSignal > 0) {
      setOpen(true);
    }
  }, [openScopeSignal]);

  const checkDiscoveryPaper = (pId) => {
    if (!pId || paperStatesMap[pId] || unresolvedMap[pId]) return;
    if (!isDiscoveryPaperId(pId)) return;
    resolvePaper(pId, activeWorkspace?.id).then((res) => {
      if (res && res.found === false) {
        setUnresolvedMap((prev) => ({ ...prev, [pId]: 'not_found' }));
      }
    });
  };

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
    if (count > 1) badge = `${count} papers`;
  } else if (activeReaderPaper) {
    label = activeReaderPaper.title;
  }

  const hasClearableScope =
    scopeMode === 'library' || count > 0 || Boolean(activeReaderPaper);
  const chipIngest = getScopeChipIngestSummary(paperIds, ingestStatusMap);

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
          title={chipIngest.showDot ? `${label} — ${chipIngest.tooltip}` : label}
        >
          {renderIcon()}
          <span className="rc-chat-chip-label">{label}</span>
          {chipIngest.showDot && (
            <span
              className="rc-chip-ingest-dot"
              aria-label={chipIngest.tooltip}
              title={chipIngest.tooltip}
            />
          )}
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
                aria-checked={false}
                disabled
                title="Whole library scope coming soon"
                className="rc-chat-scope-option disabled"
              >
                <Library size={13} />
                <span>Whole library</span>
                <span className="rc-chat-scope-soon">Coming soon</span>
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
                        className={`rc-chat-selected-row ${checked ? 'primary' : ''} ${atLimit ? 'disabled' : ''}`}
                        title={atLimit ? 'Up to 5 papers' : p.title}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          disabled={atLimit}
                          title={atLimit ? 'Up to 5 papers' : undefined}
                          onChange={() => {
                            if (!checked) checkDiscoveryPaper(pId);
                            onTogglePaperId(pId, p);
                          }}
                        />
                        <span className="rc-chat-selected-title" title={atLimit ? 'Up to 5 papers' : p.title}>
                          {p.title}
                        </span>
                        {(() => {
                          const stItem = ingestStatusMap instanceof Map ? ingestStatusMap.get(pId) : null;
                          if (stItem || isAbstractEvidence(paperStatesMap[pId]) || checked) {
                            return (
                              <PaperStatusBadge
                                statusItem={stItem}
                                paperStateFallback={paperStatesMap[pId]}
                                isSelected={checked}
                                onReadPaper={onReadPaper ? () => onReadPaper(p) : undefined}
                                onRetry={onRetryPaper ? () => onRetryPaper(pId, p) : undefined}
                                onCancel={onCancelIngest ? () => onCancelIngest(pId) : undefined}
                                onUploadPdf={onUploadPdfClick}
                              />
                            );
                          }
                          if (unresolvedMap[pId] === 'not_found') {
                            return <span className="rc-chat-scope-tag muted">Not in library yet</span>;
                          }
                          return null;
                        })()}
                      </label>
                    );
                  })}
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
          <div className="rc-chat-popover-section" style={{ paddingTop: 4 }}>
            <button
              type="button"
              className="rc-chat-scope-analyze-btn"
              onClick={() => {
                setOpen(false);
                navigate('/analysis');
              }}
              style={{
                width: '100%',
                padding: '6px 10px',
                borderRadius: 8,
                border: '1px solid var(--border-color, #444)',
                background: 'transparent',
                color: 'inherit',
                fontSize: 12,
                cursor: 'pointer',
              }}
            >
              Analyze selected papers
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
