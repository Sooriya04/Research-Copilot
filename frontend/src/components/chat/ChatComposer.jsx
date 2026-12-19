import React, { useRef, useEffect } from 'react';
import { Paperclip, ArrowUp, Square } from 'lucide-react';

export default function ChatComposer({
  input,
  loading,
  streaming,
  uploadingPdf,
  onInputChange,
  onSend,
  onStop,
  onAttachClick,
}) {
  const textareaRef = useRef(null);

  // Auto-grow textarea up to ~6 rows (~144px)
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 144)}px`;
  }, [input]);

  return (
    <div className="rc-chat-composer-wrap">
      <div className="rc-chat-composer-column">
        <div className="rc-chat-composer">
          <button
            type="button"
            className="rc-chat-icon-btn"
            onClick={onAttachClick}
            disabled={uploadingPdf}
            title={uploadingPdf ? 'Parsing PDF…' : 'Attach PDF'}
            aria-label="Attach PDF"
          >
            <Paperclip size={16} />
          </button>

          <textarea
            ref={textareaRef}
            rows={1}
            className="rc-chat-textarea"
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
            placeholder="Ask about this paper..."
          />

          {loading ? (
            <button
              type="button"
              className="rc-chat-send-btn stop"
              onClick={onStop}
              title={streaming ? 'Stop generating' : 'Cancel request'}
              aria-label={streaming ? 'Stop generating' : 'Cancel request'}
            >
              <Square size={12} fill="currentColor" />
            </button>
          ) : (
            <button
              type="button"
              className="rc-chat-send-btn"
              onClick={onSend}
              disabled={!input.trim()}
              title="Send message"
              aria-label="Send message"
            >
              <ArrowUp size={16} />
            </button>
          )}
        </div>

        <div className="rc-chat-composer-hint">
          Enter to send · Shift+Enter for newline
        </div>
      </div>
    </div>
  );
}
