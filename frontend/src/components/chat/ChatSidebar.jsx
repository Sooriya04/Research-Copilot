import React, { useState, useMemo, useRef, useEffect } from 'react';
import {
  Plus,
  MessageSquare,
  MoreHorizontal,
  Trash2,
  Pencil,
  Check,
  X,
  Loader2,
  AlertCircle,
  RotateCw,
  SlidersHorizontal,
} from 'lucide-react';

function groupThreadsByDate(threads) {
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const oneDay = 86400000;
  const startOfYesterday = startOfToday - oneDay;
  const startOfWeek = startOfToday - 7 * oneDay;

  const groups = {
    Today: [],
    Yesterday: [],
    'Previous 7 days': [],
    Older: [],
  };

  for (const t of threads || []) {
    const rawDate = t.updated_at || t.created_at;
    const ts = rawDate ? new Date(rawDate).getTime() : 0;
    if (ts >= startOfToday) groups.Today.push(t);
    else if (ts >= startOfYesterday) groups.Yesterday.push(t);
    else if (ts >= startOfWeek) groups['Previous 7 days'].push(t);
    else groups.Older.push(t);
  }

  return Object.entries(groups).filter(([, items]) => items.length > 0);
}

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
  onEditThreadInstructions,
}) {
  const [editingId, setEditingId] = useState(null);
  const [draftTitle, setDraftTitle] = useState('');
  const [menuOpenId, setMenuOpenId] = useState(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState(null);
  const menuRef = useRef(null);

  useEffect(() => {
    if (!menuOpenId && !confirmDeleteId) return undefined;
    const handleOutside = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) {
        setMenuOpenId(null);
        setConfirmDeleteId(null);
      }
    };
    const handleEsc = (e) => {
      if (e.key === 'Escape') {
        setMenuOpenId(null);
        setConfirmDeleteId(null);
      }
    };
    document.addEventListener('mousedown', handleOutside);
    document.addEventListener('keydown', handleEsc);
    return () => {
      document.removeEventListener('mousedown', handleOutside);
      document.removeEventListener('keydown', handleEsc);
    };
  }, [menuOpenId, confirmDeleteId]);

  const grouped = useMemo(() => groupThreadsByDate(threads), [threads]);

  const startRename = (thread, e) => {
    e.stopPropagation();
    setMenuOpenId(null);
    setConfirmDeleteId(null);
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
              <span>New chat</span>
            </button>
            <div className="rc-chat-sidebar-scope" title={workspaceLabel || 'Global'}>
              Scope: {workspaceLabel || 'Global'}
            </div>
          </div>

          <div className="rc-chat-thread-list">
            {threadsError && (
              <div className="rc-chat-thread-error" role="alert">
                <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                  <AlertCircle size={13} />
                  <span>{threadsError}</span>
                </div>
                {onRetryLoadThreads && (
                  <button
                    type="button"
                    onClick={onRetryLoadThreads}
                    className="btn btn-secondary btn-sm"
                  >
                    <RotateCw size={11} />
                    <span>Retry</span>
                  </button>
                )}
              </div>
            )}

            {loadingThreads && threads.length === 0 ? (
              <div className="rc-chat-thread-empty">
                <Loader2 size={13} className="animate-spin" />
                <span>Loading conversations…</span>
              </div>
            ) : !threadsError && threads.length === 0 ? (
              <div className="rc-chat-thread-empty">No conversations yet.</div>
            ) : (
              grouped.map(([groupLabel, items]) => (
                <div key={groupLabel} className="rc-chat-thread-group">
                  <div className="rc-chat-thread-group-label">{groupLabel}</div>
                  {items.map((thread) => {
                    const active = thread.id === activeThreadId;
                    const isEditing = editingId === thread.id;
                    const isMenuOpen = menuOpenId === thread.id;
                    const isConfirmingDelete = confirmDeleteId === thread.id;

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

                            <div
                              className="rc-chat-thread-menu-anchor"
                              ref={isMenuOpen || isConfirmingDelete ? menuRef : null}
                              onClick={(e) => e.stopPropagation()}
                            >
                              <button
                                type="button"
                                className="rc-chat-row-action rc-chat-thread-more"
                                onClick={() => {
                                  setConfirmDeleteId(null);
                                  setMenuOpenId(isMenuOpen ? null : thread.id);
                                }}
                                aria-label={`Thread actions for ${thread.title}`}
                                aria-expanded={isMenuOpen}
                                title="More"
                              >
                                <MoreHorizontal size={13} />
                              </button>

                              {isMenuOpen && (
                                <div className="rc-chat-popover rc-chat-thread-menu" role="menu">
                                  <button
                                    type="button"
                                    role="menuitem"
                                    className="rc-chat-menu-item"
                                    onClick={(e) => startRename(thread, e)}
                                  >
                                    <Pencil size={12} />
                                    <span>Rename</span>
                                  </button>
                                  {onEditThreadInstructions && (
                                    <button
                                      type="button"
                                      role="menuitem"
                                      className="rc-chat-menu-item"
                                      onClick={() => {
                                        setMenuOpenId(null);
                                        onEditThreadInstructions(thread);
                                      }}
                                    >
                                      <SlidersHorizontal size={12} />
                                      <span>Custom instructions</span>
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    role="menuitem"
                                    className="rc-chat-menu-item danger"
                                    onClick={() => {
                                      setMenuOpenId(null);
                                      setConfirmDeleteId(thread.id);
                                    }}
                                  >
                                    <Trash2 size={12} />
                                    <span>Delete</span>
                                  </button>
                                </div>
                              )}

                              {isConfirmingDelete && (
                                <div
                                  className="rc-chat-popover rc-chat-delete-confirm"
                                  role="dialog"
                                  aria-label="Confirm delete conversation"
                                >
                                  <div className="rc-chat-delete-confirm-text">
                                    Delete this chat?
                                  </div>
                                  <div className="rc-chat-delete-confirm-actions">
                                    <button
                                      type="button"
                                      className="btn btn-secondary btn-sm"
                                      onClick={() => setConfirmDeleteId(null)}
                                    >
                                      Cancel
                                    </button>
                                    <button
                                      type="button"
                                      className="btn btn-danger btn-sm"
                                      onClick={() => {
                                        setConfirmDeleteId(null);
                                        onDeleteThread(thread.id);
                                      }}
                                    >
                                      Delete
                                    </button>
                                  </div>
                                </div>
                              )}
                            </div>
                          </>
                        )}
                      </div>
                    );
                  })}
                </div>
              ))
            )}
          </div>
        </div>
      </aside>
    </>
  );
}
