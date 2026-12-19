import React, { useState } from 'react';
import { Plus, MessageSquare, Trash2, Pencil, Check, X, Loader2, AlertCircle, RotateCw } from 'lucide-react';

export default function ChatSidebar({
  threads,
  activeThreadId,
  workspaceLabel,
  isOpen,
  loadingThreads = false,
  threadsError = null,
  onRetryLoadThreads,
  onCloseMobile,
  onNewThread,
  onSelectThread,
  onRenameThread,
  onDeleteThread,
}) {
  const [editingId, setEditingId] = useState(null);
  const [draftTitle, setDraftTitle] = useState('');

  const startRename = (thread, e) => {
    e.stopPropagation();
    setEditingId(thread.id);
    setDraftTitle(thread.title);
  };

  const commitRename = (threadId) => {
    if (draftTitle.trim()) {
      onRenameThread(threadId, draftTitle.trim());
    }
    setEditingId(null);
    setDraftTitle('');
  };

  return (
    <>
      {isOpen && (
        <div
          className="rc-chat-sidebar-backdrop"
          onClick={onCloseMobile}
          aria-hidden="true"
        />
      )}
      <aside
        className={`rc-chat-sidebar ${isOpen ? 'open' : 'collapsed'}`}
        aria-label="Conversation history"
      >
        <div className="rc-chat-sidebar-inner">
          <div className="rc-chat-sidebar-top">
            <button
              type="button"
              className="btn btn-primary btn-sm rc-chat-new-btn"
              onClick={onNewThread}
            >
              <Plus size={14} />
              <span>New Chat</span>
            </button>
            <div className="rc-chat-sidebar-scope" title={workspaceLabel || 'Global'}>
              Scope: {workspaceLabel || 'Global'}
            </div>
          </div>

          <div className="rc-chat-thread-list">
            {threadsError && (
              <div className="rc-chat-thread-error" role="alert" style={{ padding: '10px 12px', fontSize: 12, color: 'var(--accent-red, #dc2626)', display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <AlertCircle size={13} />
                  <span>{threadsError}</span>
                </div>
                {onRetryLoadThreads && (
                  <button
                    type="button"
                    onClick={onRetryLoadThreads}
                    className="btn btn-secondary btn-sm"
                    style={{ alignSelf: 'flex-start', display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 11 }}
                  >
                    <RotateCw size={11} />
                    <span>Retry</span>
                  </button>
                )}
              </div>
            )}
            {loadingThreads && threads.length === 0 ? (
              <div className="rc-chat-thread-empty" style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 6 }}>
                <Loader2 size={13} className="animate-spin" />
                <span>Loading conversations…</span>
              </div>
            ) : !threadsError && threads.length === 0 ? (
              <div className="rc-chat-thread-empty">No conversations yet.</div>
            ) : (
              threads.map((thread) => {
                const active = thread.id === activeThreadId;
                const isEditing = editingId === thread.id;

                return (
                  <div
                    key={thread.id}
                    className={`rc-chat-thread-row ${active ? 'active' : ''}`}
                    onClick={() => !isEditing && onSelectThread(thread.id)}
                  >
                    <MessageSquare size={12} className="rc-chat-thread-icon" />
                    {isEditing ? (
                      <div
                        className="rc-chat-thread-edit"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <input
                          type="text"
                          value={draftTitle}
                          onChange={(e) => setDraftTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') commitRename(thread.id);
                            if (e.key === 'Escape') setEditingId(null);
                          }}
                          autoFocus
                        />
                        <button
                          type="button"
                          onClick={() => commitRename(thread.id)}
                          aria-label="Save conversation name"
                          className="rc-chat-row-action ok"
                        >
                          <Check size={12} />
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingId(null)}
                          aria-label="Cancel rename"
                          className="rc-chat-row-action"
                        >
                          <X size={12} />
                        </button>
                      </div>
                    ) : (
                      <>
                        <span className="rc-chat-thread-title" title={thread.title}>
                          {thread.title}
                        </span>
                        <div className="rc-chat-thread-actions">
                          <button
                            type="button"
                            onClick={(e) => startRename(thread, e)}
                            aria-label={`Rename ${thread.title}`}
                            title="Rename"
                            className="rc-chat-row-action"
                          >
                            <Pencil size={11} />
                          </button>
                          <button
                            type="button"
                            onClick={(e) => {
                              e.stopPropagation();
                              onDeleteThread(thread.id);
                            }}
                            aria-label={`Delete ${thread.title}`}
                            title="Delete"
                            className="rc-chat-row-action"
                          >
                            <Trash2 size={11} />
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                );
              })
            )}
          </div>

          <div
            className="rc-chat-sidebar-footnote"
            title="Chat threads and messages are persisted on the server"
          >
            Synced with server
          </div>
        </div>
      </aside>
    </>
  );
}
