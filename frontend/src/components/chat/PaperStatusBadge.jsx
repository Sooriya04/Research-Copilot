import React from 'react';
import { Check, Clock, Info, AlertTriangle, RotateCw, Upload, X, BookOpen } from 'lucide-react';
import { getPaperBadgeViewModel } from './ingestStatus';

/**
 * Compact, accessible status badge for paper ingestion lifecycle.
 */
export default function PaperStatusBadge({
  statusItem = null,
  paperStateFallback = null,
  isSelected = false,
  onReadPaper,
  onRetry,
  onCancel,
  onUploadPdf,
}) {
  const vm = getPaperBadgeViewModel(statusItem, { paperStateFallback, isSelected });
  if (!vm.visible) return null;

  const stop = (e, fn) => {
    e.preventDefault();
    e.stopPropagation();
    fn?.();
  };

  return (
    <span className={`rc-ingest-badge kind-${vm.kind}`} tabIndex={0} title={vm.tooltip}>
      {vm.kind === 'queued' && <Clock size={11} aria-hidden="true" />}
      {vm.kind === 'ready' && <Check size={11} aria-hidden="true" />}
      {vm.kind === 'abstract_only' && <Info size={11} aria-hidden="true" />}
      {vm.kind === 'failed' && <AlertTriangle size={11} aria-hidden="true" />}
      {vm.kind === 'not_ingested' && <BookOpen size={11} aria-hidden="true" />}

      <span className="rc-ingest-badge-label">{vm.label}</span>

      {vm.showProgress && (
        <span
          className="rc-ingest-progress"
          role="progressbar"
          aria-valuenow={vm.progress}
          aria-valuemin={0}
          aria-valuemax={100}
        >
          <span className="rc-ingest-progress-fill" style={{ width: `${vm.progress}%` }} />
        </span>
      )}

      {vm.keywordTag && (
        <span className="rc-ingest-keyword-tag" title={vm.keywordTooltip}>
          keyword search
        </span>
      )}

      {vm.showCancel && onCancel && (
        <button
          type="button"
          className="rc-ingest-inline-btn"
          onClick={(e) => stop(e, onCancel)}
          title="Cancel reading"
        >
          <X size={10} aria-hidden="true" />
          <span>Cancel</span>
        </button>
      )}

      {vm.showRetry && onRetry && (
        <button
          type="button"
          className="rc-ingest-inline-btn"
          onClick={(e) => stop(e, onRetry)}
          title="Retry reading paper"
        >
          <RotateCw size={10} aria-hidden="true" />
          <span>Retry</span>
        </button>
      )}

      {vm.showReadButton && onReadPaper && (
        <button
          type="button"
          className="rc-ingest-inline-btn"
          onClick={(e) => stop(e, onReadPaper)}
          title="Read full paper"
        >
          <span>Read paper</span>
        </button>
      )}

      {vm.showUploadButton && onUploadPdf && (
        <button
          type="button"
          className="rc-ingest-inline-btn"
          onClick={(e) => stop(e, onUploadPdf)}
          title="Upload PDF"
        >
          <Upload size={10} aria-hidden="true" />
          <span>Upload PDF</span>
        </button>
      )}
    </span>
  );
}
