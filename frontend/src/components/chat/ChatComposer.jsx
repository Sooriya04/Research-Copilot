import React from 'react';
import { Paperclip, Send, Square } from 'lucide-react';

export default function ChatComposer({
  input,
  loading,
  streaming,
  activeReaderPaper,
  activeWorkspace,
  onInputChange,
  onSend,
  onStop,
  onAttachClick,
}) {
  const placeholder = activeReaderPaper
    ? `Ask about "${activeReaderPaper.title}"... (Shift+Enter for newline)`
    : activeWorkspace
    ? `Ask in "${activeWorkspace.title}"... (Shift+Enter for newline)`
    : 'Ask a research question... (Shift+Enter for newline)';

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div
        style={{
          padding: '8px 12px',
          display: 'flex',
          alignItems: 'flex-end',
          gap: 8,
          borderRadius: 'var(--radius-md)',
          background: 'var(--bg-card)',
          border: '1px solid var(--border-subtle)',
        }}
      >
        <button
          type="button"
          onClick={onAttachClick}
          title="Attach PDF file"
          aria-label="Attach PDF file"
          style={{
            background: 'none',
            border: 'none',
            color: 'var(--text-muted)',
            cursor: 'pointer',
            padding: 6,
            borderRadius: 6,
            display: 'flex',
            alignItems: 'center',
          }}
        >
          <Paperclip size={16} />
        </button>

        <textarea
          rows={2}
          value={input}
          onChange={(e) => onInputChange(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              if (!loading && input.trim()) {
                onSend();
              }
            }
          }}
          placeholder={placeholder}
          style={{
            flex: 1,
            background: 'transparent',
            border: 'none',
            outline: 'none',
            color: 'var(--text-primary)',
            fontSize: 13.5,
            fontFamily: 'inherit',
            resize: 'vertical',
            minHeight: 38,
            maxHeight: 160,
            padding: '4px 0',
          }}
        />

        {loading ? (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={onStop}
            style={{
              padding: '7px 14px',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              fontWeight: 600,
              fontSize: 12.5,
            }}
          >
            <Square size={12} />
            <span>{streaming ? 'Stop' : 'Cancel'}</span>
          </button>
        ) : (
          <button
            type="button"
            className="btn btn-primary"
            onClick={onSend}
            disabled={!input.trim()}
            style={{
              padding: '7px 14px',
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              fontWeight: 600,
              fontSize: 12.5,
            }}
          >
            <span>Send</span>
            <Send size={13} />
          </button>
        )}
      </div>
      <div style={{ fontSize: 10.5, color: 'var(--text-muted)', display: 'flex', justifyContent: 'space-between', padding: '0 4px' }}>
        <span>
          Context: {activeReaderPaper ? activeReaderPaper.title : activeWorkspace ? activeWorkspace.title : 'Global Chat'}
        </span>
        <span>Enter to send · Shift+Enter for newline</span>
      </div>
    </div>
  );
}
