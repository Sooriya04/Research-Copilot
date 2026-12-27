/**
 * Module: frontend/src/views/novelty/AnalysisExecutionBar.jsx
 *
 * What this file does:
 * Renders Area C (Analysis Execution) of the Research Novelty Studio.
 * Displays an honest indeterminate progress indicator with elapsed seconds,
 * a Cancel button (AbortController), last-run telemetry, and error alerts.
 */

import React from 'react';
import { Play, RotateCw, Square, Loader2, AlertCircle } from 'lucide-react';

export default function AnalysisExecutionBar({
  running,
  elapsedSeconds = 0,
  runError,
  lastTelemetry,
  onRun,
  onCancel,
}) {
  return (
    <section className="nov-card nov-exec-card">
      <div className="nov-exec-top">
        <div>
          <span className="nov-section-kicker">C. Analysis Execution</span>
          <p className="nov-muted-sm">
            {running
              ? `Analyzing… ${elapsedSeconds}s`
              : lastTelemetry
              ? `Last run completed in ${Math.round(lastTelemetry.duration_ms || 0)} ms (${
                  lastTelemetry.proposals_generated || 0
                } proposals${lastTelemetry.cached ? ', cached' : ''})`
              : 'Synthesize grounded research gaps, candidates, and structured proposals.'}
          </p>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          {running && (
            <button
              type="button"
              className="nov-btn secondary"
              onClick={onCancel}
            >
              <Square size={13} />
              Cancel
            </button>
          )}
          <button
            type="button"
            className="nov-btn primary"
            onClick={onRun}
            disabled={running}
          >
            {running ? (
              <>
                <Loader2 size={14} className="animate-spin" />
                Analyzing… {elapsedSeconds}s
              </>
            ) : runError ? (
              <>
                <RotateCw size={14} />
                Retry Analysis
              </>
            ) : (
              <>
                <Play size={14} />
                Run Novelty Analysis
              </>
            )}
          </button>
        </div>
      </div>

      {running && (
        <div
          className="nov-progress-indeterminate"
          role="progressbar"
          aria-valuetext={`Analyzing… ${elapsedSeconds}s`}
        >
          <div className="nov-progress-indeterminate-bar" />
        </div>
      )}

      {runError && (
        <div className="nov-error-inline">
          <AlertCircle size={14} />
          <span>{runError}</span>
        </div>
      )}
    </section>
  );
}
