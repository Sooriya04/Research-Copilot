import React, { useRef, useEffect, useLayoutEffect } from 'react';
import { Loader2, AlertCircle, RotateCw } from 'lucide-react';
import ChatMessage from './ChatMessage';
import EmptyState from './EmptyState';

export default function ChatMessageList({
  messages,
  loading,
  streaming,
  loadingMessages = false,
  loadingOlder = false,
  hasMoreMessages = false,
  messagesError = null,
  copiedIndex,
  suggestedActions,
  onSendPrompt,
  onCopyMessage,
  onRetryLast,
  onLoadOlder,
  onRetryLoadMessages,
  onOpenCitation,
  onOpenCitationInReader,
  onOpenDrawer,
}) {
  const containerRef = useRef(null);
  const bottomRef = useRef(null);
  const shouldStickToBottomRef = useRef(true);
  const prevScrollHeightRef = useRef(null);
  const prevFirstMsgIdRef = useRef(null);

  const handleScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    shouldStickToBottomRef.current = distanceFromBottom < 80;

    if (
      el.scrollTop < 60 &&
      hasMoreMessages &&
      !loadingOlder &&
      !loadingMessages &&
      typeof onLoadOlder === 'function'
    ) {
      prevScrollHeightRef.current = el.scrollHeight;
      onLoadOlder();
    }
  };

  useLayoutEffect(() => {
    const el = containerRef.current;
    const firstId = messages[0]?.id ?? null;
    if (
      el &&
      prevScrollHeightRef.current != null &&
      prevFirstMsgIdRef.current !== null &&
      firstId !== prevFirstMsgIdRef.current
    ) {
      const delta = el.scrollHeight - prevScrollHeightRef.current;
      if (delta > 0) {
        el.scrollTop += delta;
      }
      prevScrollHeightRef.current = null;
    }
    prevFirstMsgIdRef.current = firstId;
  }, [messages]);

  useEffect(() => {
    if (shouldStickToBottomRef.current) {
      bottomRef.current?.scrollIntoView({ behavior: 'smooth' });
    }
  }, [messages, loading]);

  const isEmpty = messages.length === 0;

  return (
    <div ref={containerRef} onScroll={handleScroll} className="rc-chat-scroll">
      <div className="rc-chat-column">
        {loadingOlder && (
          <div className="rc-chat-loading" style={{ justifyContent: 'center', padding: '8px 0' }}>
            <Loader2 size={13} className="animate-spin" style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <span>Loading older messages…</span>
          </div>
        )}

        {hasMoreMessages && !loadingOlder && !loadingMessages && typeof onLoadOlder === 'function' && (
          <div style={{ display: 'flex', justifyContent: 'center', padding: '6px 0' }}>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => {
                if (containerRef.current) {
                  prevScrollHeightRef.current = containerRef.current.scrollHeight;
                }
                onLoadOlder();
              }}
              style={{ fontSize: 11.5 }}
            >
              Load older messages
            </button>
          </div>
        )}

        {messagesError && (
          <div className="rc-chat-error-banner" role="alert" style={{ marginBottom: 12, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10 }}>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <AlertCircle size={14} />
              <span>{messagesError}</span>
            </span>
            {onRetryLoadMessages && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={onRetryLoadMessages}
                style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 11 }}
              >
                <RotateCw size={11} />
                <span>Retry</span>
              </button>
            )}
          </div>
        )}

        {loadingMessages && isEmpty ? (
          <div className="rc-chat-loading" style={{ justifyContent: 'center', padding: '48px 0' }}>
            <Loader2 size={16} className="animate-spin" style={{ color: 'var(--accent-blue, #2563eb)' }} />
            <span>Loading conversation…</span>
          </div>
        ) : isEmpty ? (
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
