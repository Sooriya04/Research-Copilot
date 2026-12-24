import React, { useState } from 'react';
import { AlertTriangle, Check, Copy, Info, RotateCw, X } from 'lucide-react';
import { getEmbedderBannerViewModel } from './embedderStatus';

export default function EmbedderBanner({
  status,
  apiAvailable,
  hasPaperInScope,
  recoveredBanner,
  dismissedReason,
  reindexError,
  onDismiss,
  onCheckAgain,
  onReindexNow,
}) {
  const [copied, setCopied] = useState(false);
  const vm = getEmbedderBannerViewModel(status, {
    hasPaperInScope,
    apiAvailable,
    dismissedReason,
    reindexError,
    recoveredBanner,
  });

  if (!vm.visible) return null;

  const handleCopy = () => {
    if (!vm.command) return;
    navigator.clipboard?.writeText(vm.command).catch(() => {});
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  return (
    <div
      className={`rc-embedder-banner kind-${vm.kind}`}
      role="status"
      aria-live="polite"
    >
      <span className="rc-embedder-banner-main">
        {vm.kind === 'down' && <AlertTriangle size={13} aria-hidden="true" />}
        {vm.kind === 'reindexing' && <Info size={13} aria-hidden="true" />}
        {vm.kind === 'recovered' && <Check size={13} aria-hidden="true" />}
        <span>{vm.text}</span>
        {vm.command && (
          <code className="rc-embedder-cmd">
            <span>{vm.command}</span>
            {vm.showCopyCommand && (
              <button
                type="button"
                className="rc-ingest-inline-btn"
                onClick={handleCopy}
                title="Copy command"
                aria-label="Copy pull command"
              >
                {copied ? <Check size={10} /> : <Copy size={10} />}
              </button>
            )}
          </code>
        )}
        {vm.reindexError && (
          <span className="rc-embedder-error">{vm.reindexError}</span>
        )}
      </span>

      <span className="rc-embedder-banner-actions">
        {vm.showCheckAgain && onCheckAgain && (
          <button
            type="button"
            className="rc-ingest-inline-btn"
            onClick={onCheckAgain}
          >
            <RotateCw size={10} aria-hidden="true" />
            <span>Check again</span>
          </button>
        )}
        {vm.showReindexButton && onReindexNow && (
          <button
            type="button"
            className="rc-ingest-inline-btn"
            onClick={onReindexNow}
          >
            Re-index now
          </button>
        )}
        {vm.showDismiss && onDismiss && (
          <button
            type="button"
            className="rc-embedder-dismiss"
            onClick={() => onDismiss(vm.reason)}
            aria-label="Dismiss banner"
            title="Dismiss"
          >
            <X size={12} />
          </button>
        )}
      </span>
    </div>
  );
}
