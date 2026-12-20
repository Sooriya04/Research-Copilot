import React from 'react';

const SINGLE_SUGGESTIONS = [
  'Summarize the key contributions',
  'What are the limitations?',
  'Explain the method step by step',
  'How does it compare to its baselines?',
];

const MULTI_SUGGESTIONS = [
  'Compare the core methods across these papers',
  'What are the shared limitations?',
  'Which benchmarks and metrics do they use?',
  'Synthesize the main empirical findings',
];

const LIBRARY_SUGGESTIONS = [
  'What themes connect my papers?',
  'Which open research gaps appear across my library?',
  'Compare the strongest baselines across saved work',
  'Suggest a follow-up experiment grounded in my library',
];

export default function EmptyState({
  scopeMode = 'single',
  scopeTitle = '',
  paperCount = 0,
  loading = false,
  onSelectPrompt,
}) {
  let heading = scopeTitle || 'Research Chat';
  let subtitle = 'Ask questions, inspect citations, or explore research directions.';
  let suggestions = SINGLE_SUGGESTIONS;

  if (scopeMode === 'library') {
    heading = 'Whole library';
    subtitle = 'Ask questions across your saved papers and research collection.';
    suggestions = LIBRARY_SUGGESTIONS;
  } else if (scopeMode === 'selected' && paperCount > 1) {
    heading = `${paperCount} selected papers`;
    subtitle = 'Compare methods, baselines, and findings across your selection.';
    suggestions = MULTI_SUGGESTIONS;
  } else if (scopeTitle) {
    subtitle = 'Grounded conversation with inline page and section citations.';
  }

  return (
    <div className="rc-chat-empty">
      <h2 className="rc-chat-empty-title">{heading}</h2>
      <p className="rc-chat-empty-desc">{subtitle}</p>
      <div className="rc-chat-empty-grid">
        {suggestions.map((prompt) => (
          <button
            key={prompt}
            type="button"
            className="rc-chat-prompt-card"
            onClick={() => onSelectPrompt(prompt)}
            disabled={loading}
          >
            {prompt}
          </button>
        ))}
      </div>
    </div>
  );
}
