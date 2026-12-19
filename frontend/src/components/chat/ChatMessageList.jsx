import React, { useRef, useEffect } from 'react';
import { Loader2 } from 'lucide-react';
import ChatMessage from './ChatMessage';
import EmptyState from './EmptyState';

export default function ChatMessageList({
  messages,
  loading,
  streaming,
  copiedIndex,
  suggestedActions,
  onSendPrompt,
  onCopyMessage,
  onRetryLast,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenDrawer,
}) {
  const containerRef = useRef(null);
  const bottomRef = useRef(null);
  const shouldStickToBottomRef = useRef(true);

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    shouldStickToBottomRef.current = distanceFromBottom < 80;
  };

  useEffect(() => {
    if (shouldStickToBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages, loading]);

  const isEmpty = messages.length === 0;

  return (
    <div ref={containerRef} onScroll={handleScroll} className="rc-chat-scroll">
      <div className="rc-chat-column">
        {isEmpty ? (
          <EmptyState
            suggestedActions={suggestedActions}
            loading={loading}
            onSelectPrompt={onSendPrompt}
          />
        ) : (
          messages.map((msg, idx) => (
            <ChatMessage
              key={msg.id || idx}
              msg={msg}
              isCopied={copiedIndex === idx}
              isStreamingLast={streaming && idx === messages.length - 1}
              onCopy={() => onCopyMessage(msg.content, idx)}
              onRetry={msg.isError && idx === messages.length - 1 ? onRetryLast : null}
              onOpenCitation={onOpenCitation}
              onOpenCitationInReader={onOpenCitationInReader}
              onOpenDrawer={onOpenDrawer}
            />
          ))
        )}

        {loading && !streaming && (
          <div className="rc-chat-loading">
            <Loader2 size={14} className="animate-spin" style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <span>Generating response…</span>
          </div>
        )}

        <div ref={bottomRef} />
      </div>
    </div>
  );
}
