import React from 'react';
import { PanelLeft, BookOpen } from 'lucide-react';
import ContextChip from './ContextChip';

export default function ChatHeader({
  showThreadSidebar,
  onToggleSidebar,
  scopeMode,
  paperIds,
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  selectedPapers,
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSelectScopeMode,
  onTogglePaperId,
  onClearScope,
  onOpenReader,
}) {
  const canOpenReader = Boolean(activeReaderPaper || (paperIds && paperIds.length > 0));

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
          onSelectWorkspace={onSelectWorkspace}
          onDeactivateWorkspace={onDeactivateWorkspace}
          onSelectScopeMode={onSelectScopeMode}
          onTogglePaperId={onTogglePaperId}
          onClearScope={onClearScope}
        />
      </div>

      <div className="rc-chat-header-right">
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
