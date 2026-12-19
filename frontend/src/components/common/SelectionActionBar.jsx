import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { MessageSquare, FlaskConical, Bookmark, X, Loader2 } from 'lucide-react';
import { useApp } from '../../context/AppContext';
import { MAX_SELECTED_PAPERS } from '../../utils/researchState';
import { savePapersToWorkspaceLibrary } from '../../utils/paperActions';

export default function SelectionActionBar({ onFeedback }) {
  const navigate = useNavigate();
  const {
    selectedPapers,
    clearSelectedPapers,
    setActiveReaderPaper,
    activeWorkspace,
    updateWorkspaceInState,
  } = useApp();

  const [saving, setSaving] = useState(false);

  if (!selectedPapers || selectedPapers.length === 0) {
    return null;
  }

  const handleChatWithSelected = () => {
    setActiveReaderPaper(selectedPapers[0]);
    navigate('/chat');
  };

  const handleAnalyzeSelected = () => {
    navigate('/novelty?tab=compare');
  };

  const handleSaveSelected = async () => {
    if (saving || !activeWorkspace?.id) return;
    setSaving(true);
    const result = await savePapersToWorkspaceLibrary(selectedPapers, activeWorkspace, {
      storage: typeof localStorage !== 'undefined' ? localStorage : null,
    });
    setSaving(false);
    if (result.ok && result.workspace) {
      updateWorkspaceInState(result.workspace);
    }
    if (typeof onFeedback === 'function') {
      onFeedback(result.message);
    }
  };

  return (
    <div
      id="selection-action-bar"
      role="region"
      aria-label="Selected papers actions"
      style={{
        position: 'sticky',
        bottom: 14,
        zIndex: 30,
        marginTop: 14,
        padding: '10px 16px',
        background: 'var(--bg-card)',
        border: '1px solid var(--accent-blue, #2563eb)',
        borderRadius: 'var(--radius-md, 8px)',
        boxShadow: 'var(--shadow-md)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'space-between',
        flexWrap: 'wrap',
        gap: 10,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
        <span className="badge badge-blue" style={{ fontSize: 11.5, fontWeight: 600 }}>
          {selectedPapers.length} / {MAX_SELECTED_PAPERS} Selected
        </span>
        {selectedPapers.length > 1 && (
          <span style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
            Chat grounds on primary paper while preserving full selection
          </span>
        )}
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          onClick={handleChatWithSelected}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11.5 }}
          title="Open Research Chat with selected paper context"
        >
          <MessageSquare size={13} />
          <span>Chat with Selected</span>
        </button>

        <button
          type="button"
          className="btn btn-primary btn-sm"
          onClick={handleAnalyzeSelected}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11.5 }}
          title="Compare and analyze selected papers"
        >
          <FlaskConical size={13} />
          <span>Analyze Selected</span>
        </button>

        {activeWorkspace?.id && (
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={handleSaveSelected}
            disabled={saving}
            style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11.5 }}
            title={`Save selected papers to "${activeWorkspace.title}"`}
          >
            {saving ? <Loader2 size={13} className="animate-spin" /> : <Bookmark size={13} />}
            <span>{saving ? 'Saving...' : 'Save to Library'}</span>
          </button>
        )}

        <button
          type="button"
          className="btn btn-secondary btn-sm"
          onClick={clearSelectedPapers}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 11.5, color: 'var(--text-muted)' }}
          title="Clear selection"
        >
          <X size={13} />
          <span>Clear Selection</span>
        </button>
      </div>
    </div>
  );
}
