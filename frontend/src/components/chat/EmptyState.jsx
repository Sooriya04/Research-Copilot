import React from 'react';

export default function EmptyState({ suggestedActions, loading, onSelectPrompt }) {
  return (
    <div className="rc-chat-empty">
      <h2 className="rc-chat-empty-title">Start a research conversation</h2>
      <p className="rc-chat-empty-desc">
        Ask questions, check citations, or pick a prompt to begin.
      </p>
      <div className="rc-chat-empty-prompts">
        {suggestedActions.slice(0, 4).map((action) => (
          <button
            key={action.title}
            type="button"
            className="rc-chat-prompt-chip"
            onClick={() => onSelectPrompt(action.prompt)}
            disabled={loading}
          >
            {action.title}
          </button>
        ))}
      </div>
    </div>
  );
}
