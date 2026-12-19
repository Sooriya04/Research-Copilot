import React, { useState } from 'react';
import { Plus, MessageSquare, Trash2, Pencil, Check, X } from 'lucide-react';

export default function ChatSidebar({
  threads,
  activeThreadId,
  workspaceLabel,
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
    <aside
      aria-label="Conversation history"
      style={{
        width: 220,
        flexShrink: 0,
        background: 'var(--bg-card)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-md)',
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
      }}
    >
      <div style={{ padding: '10px 10px 8px', borderBottom: '1px solid var(--border-subtle)' }}>
        <button
          type="button"
          className="btn btn-primary btn-sm"
          onClick={onNewThread}
          style={{ width: '100%', display: 'inline-flex', alignItems: 'center', justifyContent: 'center', gap: 5, fontSize: 12 }}
        >
          <Plus size={13} />
          <span>New Chat</span>
        </button>
        <div style={{ fontSize: 10.5, color: 'var(--text-muted)', marginTop: 6, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          Scope: <strong>{workspaceLabel || 'Global'}</strong>
        </div>
      </div>

      <div style={{ flex: 1, overflowY: 'auto', padding: 6, display: 'flex', flexDirection: 'column', gap: 3 }}>
        {threads.length === 0 ? (
          <div style={{ padding: '16px 8px', fontSize: 11.5, color: 'var(--text-muted)', textAlign: 'center' }}>
            No conversations yet.
          </div>
        ) : (
          threads.map((thread) => {
            const active = thread.id === activeThreadId;
            const isEditing = editingId === thread.id;

            return (
              <div
                key={thread.id}
                onClick={() => !isEditing && onSelectThread(thread.id)}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  padding: '6px 8px',
                  borderRadius: 'var(--radius-sm, 6px)',
                  background: active ? 'var(--bg-subtle)' : 'transparent',
                  border: `1px solid ${active ? 'var(--border-hover)' : 'transparent'}`,
                  cursor: 'pointer',
                  fontSize: 12,
                  color: active ? 'var(--text-primary)' : 'var(--text-secondary)',
                }}
              >
                <MessageSquare size={12} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
                {isEditing ? (
                  <div style={{ display: 'flex', alignItems: 'center', gap: 3, flex: 1, minWidth: 0 }} onClick={(e) => e.stopPropagation()}>
                    <input
                      type="text"
                      value={draftTitle}
                      onChange={(e) => setDraftTitle(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') commitRename(thread.id);
                        if (e.key === 'Escape') setEditingId(null);
                      }}
                      autoFocus
                      style={{
                        flex: 1,
                        minWidth: 0,
                        fontSize: 11.5,
                        padding: '1px 4px',
                        borderRadius: 4,
                        border: '1px solid var(--border-focus)',
                        background: 'var(--bg-input)',
                        color: 'var(--text-primary)',
                      }}
                    />
                    <button
                      type="button"
                      onClick={() => commitRename(thread.id)}
                      aria-label="Save conversation name"
                      style={{ background: 'none', border: 'none', color: 'var(--accent-emerald)', cursor: 'pointer', padding: 1 }}
                    >
                      <Check size={12} />
                    </button>
                    <button
                      type="button"
                      onClick={() => setEditingId(null)}
                      aria-label="Cancel rename"
                      style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 1 }}
                    >
                      <X size={12} />
                    </button>
                  </div>
                ) : (
                  <>
                    <span
                      style={{
                        flex: 1,
                        minWidth: 0,
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                        fontWeight: active ? 600 : 400,
                      }}
                      title={thread.title}
                    >
                      {thread.title}
                    </span>
                    <button
                      type="button"
                      onClick={(e) => startRename(thread, e)}
                      aria-label={`Rename ${thread.title}`}
                      title="Rename"
                      style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 1, display: 'inline-flex' }}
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
                      style={{ background: 'none', border: 'none', color: 'var(--text-muted)', cursor: 'pointer', padding: 1, display: 'inline-flex' }}
                    >
                      <Trash2 size={11} />
                    </button>
                  </>
                )}
              </div>
            );
          })
        )}
      </div>

      <div style={{ padding: '7px 10px', borderTop: '1px solid var(--border-subtle)', fontSize: 10.5, color: 'var(--text-muted)' }}>
        Stored locally in browser
      </div>
    </aside>
  );
}
