import React from 'react';
import { BookOpen, Layers, X, AlertTriangle } from 'lucide-react';
import { MAX_SELECTED_PAPERS, getPaperIdentity } from '../../utils/researchState';

export default function ChatContextIndicator({
  activeReaderPaper,
  selectedPapers,
  primaryPaperId,
  onSetPrimaryPaper,
  onDetachPrimaryPaper,
  onRemoveSelectedPaper,
}) {
  const hasMultipleSelected = Array.isArray(selectedPapers) && selectedPapers.length > 1;
  if (!activeReaderPaper && !hasMultipleSelected) return null;

  return (
    <div
      style={{
        padding: '8px 12px',
        background: 'var(--bg-subtle)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-sm, 6px)',
        display: 'flex',
        flexDirection: 'column',
        gap: 6,
        fontSize: 12,
      }}
    >
      {activeReaderPaper && (
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
            <BookOpen size={13} style={{ color: 'var(--accent-blue, #2563eb)', flexShrink: 0 }} />
            <span style={{ color: 'var(--text-muted)', fontWeight: 600, flexShrink: 0 }}>Active Paper:</span>
            <span style={{ color: 'var(--text-primary)', fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {activeReaderPaper.title}
            </span>
            {activeReaderPaper.year && (
              <span style={{ color: 'var(--text-muted)', flexShrink: 0 }}>({activeReaderPaper.year})</span>
            )}
          </div>
          <button
            type="button"
            onClick={onDetachPrimaryPaper}
            title="Detach active paper"
            aria-label="Detach active paper"
            style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 2 }}
          >
            <X size={13} />
          </button>
        </div>
      )}

      {hasMultipleSelected && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <Layers size={12} style={{ color: 'var(--text-muted)' }} />
            <span style={{ fontSize: 11, color: 'var(--text-muted)', fontWeight: 600 }}>
              Selected ({selectedPapers.length}/{MAX_SELECTED_PAPERS}):
            </span>
            {selectedPapers.map((p) => {
              const pId = getPaperIdentity(p);
              const isPrimary = primaryPaperId && pId === primaryPaperId;
              return (
                <span
                  key={pId}
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 4,
                    padding: '2px 7px',
                    borderRadius: 'var(--radius-pill)',
                    fontSize: 11,
                    background: isPrimary ? 'var(--bg-accent-subtle)' : 'var(--bg-card)',
                    border: `1px solid ${isPrimary ? 'var(--accent-blue, #2563eb)' : 'var(--border-subtle)'}`,
                    color: 'var(--text-primary)',
                  }}
                >
                  <button
                    type="button"
                    onClick={() => onSetPrimaryPaper(p)}
                    title="Use as primary grounding paper"
                    style={{
                      background: 'none',
                      border: 'none',
                      color: 'inherit',
                      fontSize: 11,
                      cursor: 'pointer',
                      padding: 0,
                      maxWidth: 180,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {p.title}
                  </button>
                  <button
                    type="button"
                    onClick={() => onRemoveSelectedPaper(pId)}
                    title="Remove from selection"
                    aria-label={`Remove ${p.title}`}
                    style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 0, display: 'inline-flex' }}
                  >
                    <X size={11} />
                  </button>
                </span>
              );
            })}
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 11, color: 'var(--accent-amber)' }}>
            <AlertTriangle size={12} />
            <span>
              {selectedPapers.length} papers selected — grounded on primary paper; multi-paper RAG not yet supported by the backend.
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
