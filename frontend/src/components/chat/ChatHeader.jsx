import React, { useState, useRef, useEffect } from 'react';
import { PanelLeft, BookOpen, SlidersHorizontal } from 'lucide-react';
import ContextChip from './ContextChip';

const MAX_CUSTOM_INSTRUCTIONS_CHARS = 4000;

export default function ChatHeader({
  showThreadSidebar,
  onToggleSidebar,
  scopeMode,
  paperIds,
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  selectedPapers,
  activeThread = null,
  draftSystemPrompt = '',
  instructionsOpenSignal = 0,
  paperStatesMap = {},
  ingestStatusMap = null,
  openScopeSignal = 0,
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSelectScopeMode,
  onTogglePaperId,
  onClearScope,
  onOpenReader,
  onSaveCustomInstructions,
  onReadPaper,
  onRetryPaper,
  onCancelIngest,
  onUploadPdfClick,
}) {
  const canOpenReader = Boolean(activeReaderPaper || (paperIds && paperIds.length > 0));
  const [instOpen, setInstOpen] = useState(false);
  const currentPrompt = activeThread ? (activeThread.system_prompt || '') : (draftSystemPrompt || '');
  const [draft, setDraft] = useState(currentPrompt);
  const [saving, setSaving] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  const instRef = useRef(null);

  useEffect(() => {
    setDraft(currentPrompt);
    setErrorMsg('');
  }, [activeThread?.id, currentPrompt]);

  useEffect(() => {
    if (instructionsOpenSignal > 0) {
      setInstOpen(true);
    }
  }, [instructionsOpenSignal]);

  useEffect(() => {
    if (!instOpen) return undefined;
    const handleOutside = (e) => {
      if (instRef.current && !instRef.current.contains(e.target)) {
        setInstOpen(false);
      }
    };
    const handleEsc = (e) => {
      if (e.key === 'Escape') setInstOpen(false);
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [instOpen]);

  const hasInstructions = Boolean(currentPrompt.trim());

  const handleSave = async (nextVal) => {
    if (!onSaveCustomInstructions) return;
    const clean = String(nextVal ?? '').trim();
    if (clean.length > MAX_CUSTOM_INSTRUCTIONS_CHARS) {
      setErrorMsg(`Max ${MAX_CUSTOM_INSTRUCTIONS_CHARS} characters.`);
      return;
    }
    setSaving(true);
    setErrorMsg('');
    try {
      await onSaveCustomInstructions(activeThread?.id || null, clean);
      setInstOpen(false);
    } catch (err) {
      setErrorMsg(err?.message || 'Failed to save instructions.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <header className="rc-chat-header">
      <div className="rc-chat-header-left">
        <button
          type="button"
          className="rc-chat-icon-btn"
          onClick={onToggleSidebar}
          title={showThreadSidebar ? 'Hide conversations' : 'Show conversations'}
          aria-label="Toggle conversations sidebar"
        >
          <PanelLeft size={16} />
        </button>

        <h1 className="rc-chat-title">Research Chat</h1>

        <ContextChip
          scopeMode={scopeMode}
          paperIds={paperIds}
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          workspaces={workspaces}
          selectedPapers={selectedPapers}
          paperStatesMap={paperStatesMap}
          ingestStatusMap={ingestStatusMap}
          openScopeSignal={openScopeSignal}
          onSelectWorkspace={onSelectWorkspace}
          onDeactivateWorkspace={onDeactivateWorkspace}
          onSelectScopeMode={onSelectScopeMode}
          onTogglePaperId={onTogglePaperId}
          onClearScope={onClearScope}
          onReadPaper={onReadPaper}
          onRetryPaper={onRetryPaper}
          onCancelIngest={onCancelIngest}
          onUploadPdfClick={onUploadPdfClick}
        />
      </div>

      <div className="rc-chat-header-right">
        {onSaveCustomInstructions && (
          <div className="rc-chat-popover-anchor" ref={instRef}>
            <button
              type="button"
              className={`rc-chat-icon-btn ${instOpen ? 'active' : ''}`}
              onClick={() => setInstOpen((v) => !v)}
              title={hasInstructions ? 'Custom instructions on' : 'Custom instructions'}
              aria-label="Custom instructions"
              aria-expanded={instOpen}
            >
              <SlidersHorizontal size={16} />
              {hasInstructions && <span className="rc-chat-icon-dot" aria-hidden="true" />}
            </button>

            {instOpen && (
              <div
                className="rc-chat-popover rc-chat-instructions-popover"
                role="dialog"
                aria-label="Thread custom instructions"
              >
                <div className="rc-chat-popover-label">Custom instructions</div>
                <p className="rc-chat-popover-meta">
                  Style and focus only — cannot override paper grounding or citation rules.
                </p>
                <textarea
                  className="rc-chat-instructions-textarea"
                  rows={4}
                  maxLength={MAX_CUSTOM_INSTRUCTIONS_CHARS + 50}
                  value={draft}
                  onChange={(e) => {
                    setDraft(e.target.value);
                    setErrorMsg('');
                  }}
                  onKeyDown={(e) => {
                    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                      e.preventDefault();
                      if (!saving && draft.trim().length <= MAX_CUSTOM_INSTRUCTIONS_CHARS) {
                        handleSave(draft);
                      }
                    } else if (e.key === 'Escape') {
                      e.stopPropagation();
                      setDraft(currentPrompt);
                      setInstOpen(false);
                    }
                  }}
                  placeholder="e.g. Focus on experimental methodology and equations."
                />
                <div className="rc-chat-instructions-footer">
                  <span className="rc-chat-popover-meta">
                    {draft.trim().length}/{MAX_CUSTOM_INSTRUCTIONS_CHARS}
                  </span>
                  <div className="rc-chat-instructions-actions">
                    {hasInstructions && (
                      <button
                        type="button"
                        className="btn btn-secondary btn-sm"
                        disabled={saving}
                        onClick={() => {
                          setDraft('');
                          handleSave('');
                        }}
                      >
                        Clear
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      disabled={saving || draft.trim().length > MAX_CUSTOM_INSTRUCTIONS_CHARS}
                      onClick={() => handleSave(draft)}
                    >
                      {saving ? 'Saving…' : 'Save'}
                    </button>
                  </div>
                </div>
                {errorMsg && <div className="rc-chat-param-hint">{errorMsg}</div>}
              </div>
            )}
          </div>
        )}

        {canOpenReader && (
          <button
            type="button"
            className="rc-chat-icon-btn"
            onClick={onOpenReader}
            title="Open in Paper Reader"
            aria-label="Open in Paper Reader"
          >
            <BookOpen size={16} />
          </button>
        )}
      </div>
    </header>
  );
}
