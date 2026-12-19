import React from 'react';
import { PanelLeft, BookOpen, SlidersHorizontal } from 'lucide-react';
import ContextChip from './ContextChip';
import SettingsPopover from './SettingsPopover';

export default function ChatHeader({
  showThreadSidebar,
  onToggleSidebar,
  activeReaderPaper,
  activeWorkspace,
  workspaces,
  workspaceMemories,
  selectedPapers,
  primaryPaperId,
  onSelectWorkspace,
  onDeactivateWorkspace,
  onSetPrimaryPaper,
  onDetachPrimaryPaper,
  onRemoveSelectedPaper,
  onOpenReader,
  settingsOpen,
  onToggleSettings,
  onCloseSettings,
  researchMode,
  researchModes,
  onChangeMode,
  providers,
  selectedProviderId,
  onChangeProvider,
  onOpenConfigModal,
}) {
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
          activeReaderPaper={activeReaderPaper}
          activeWorkspace={activeWorkspace}
          workspaces={workspaces}
          selectedPapers={selectedPapers}
          primaryPaperId={primaryPaperId}
          onSelectWorkspace={onSelectWorkspace}
          onDeactivateWorkspace={onDeactivateWorkspace}
          onSetPrimaryPaper={onSetPrimaryPaper}
          onDetachPrimaryPaper={onDetachPrimaryPaper}
          onRemoveSelectedPaper={onRemoveSelectedPaper}
        />
      </div>

      <div className="rc-chat-header-right">
        {activeReaderPaper && (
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

        <div className="rc-chat-popover-anchor">
          <button
            type="button"
            className={`rc-chat-icon-btn ${settingsOpen ? 'active' : ''}`}
            onClick={onToggleSettings}
            title="Chat mode & model settings"
            aria-label="Chat mode and model settings"
            aria-expanded={settingsOpen}
          >
            <SlidersHorizontal size={16} />
          </button>

          {settingsOpen && (
            <SettingsPopover
              researchMode={researchMode}
              researchModes={researchModes}
              onChangeMode={onChangeMode}
              providers={providers}
              selectedProviderId={selectedProviderId}
              onChangeProvider={onChangeProvider}
              workspaceMemoriesCount={workspaceMemories?.length || 0}
              onOpenConfigModal={() => {
                onCloseSettings();
                onOpenConfigModal();
              }}
              onClose={onCloseSettings}
            />
          )}
        </div>
      </div>
    </header>
  );
}
