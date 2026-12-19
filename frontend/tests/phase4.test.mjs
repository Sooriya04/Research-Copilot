import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { normalizeChatCitations } from '../src/utils/researchState.js';

test('normalizeChatCitations maps real backend citations and never fabricates missing ones', () => {
  assert.deepEqual(normalizeChatCitations([], { id: 'p1', title: 'Paper' }), []);
  assert.deepEqual(normalizeChatCitations(null), []);

  const mapped = normalizeChatCitations(
    [
      {
        chunk_id: 'ch-1',
        page: 4,
        section: 'Methodology',
        excerpt: 'Selective state spaces scale linearly.',
        score: 0.91,
        highlight_rects: [{ x: 0.1, y: 0.2, w: 0.4, h: 0.05 }],
      },
      {
        page_number: '7',
        content: 'Table 2 reports perplexity.',
      },
    ],
    { id: 'arxiv:2312.00752', title: 'Mamba' }
  );

  assert.equal(mapped.length, 2);
  assert.equal(mapped[0].id, 'ch-1');
  assert.equal(mapped[0].page, 4);
  assert.equal(mapped[0].section, 'Methodology');
  assert.equal(mapped[0].quote, 'Selective state spaces scale linearly.');
  assert.equal(mapped[0].paper_id, 'arxiv:2312.00752');
  assert.equal(mapped[0].paper_title, 'Mamba');
  assert.equal(mapped[0].score, 0.91);
  assert.equal(mapped[0].highlight_rects.length, 1);

  assert.equal(mapped[1].page, 7);
  assert.equal(mapped[1].quote, 'Table 2 reports perplexity.');
});

test('ChatView supports context modes, citations, streaming, provider selection, and persistence', () => {
  const src = fs.readFileSync(path.resolve('src/views/ChatView.jsx'), 'utf8');

  // Context modes & limitation messaging
  assert.ok(src.includes('Single Paper'));
  assert.ok(src.includes('selectedPapers'));
  assert.ok(src.includes('removeSelectedPaper'));
  assert.ok(src.includes('multi-paper RAG not yet supported'));
  assert.ok(src.includes('switchWorkspace'));
  assert.ok(src.includes('deactivateWorkspace'));

  // Persistence guards
  assert.ok(src.includes('loadedWsKeyRef'));
  assert.ok(src.includes('loadChatHistory'));
  assert.ok(src.includes('saveChatHistory'));

  // Citations & evidence drawer reuse (no fake enrichPaperGrounding)
  assert.ok(src.includes('CitationChip'));
  assert.ok(src.includes('WebCitationChip'));
  assert.ok(src.includes('EvidenceInspectionPanel'));
  assert.ok(src.includes('EvidenceDrawer'));
  assert.ok(src.includes('navigateToCitation'));
  assert.ok(!src.includes('enrichPaperGrounding'));

  // Streaming & provider selector
  assert.ok(src.includes('/api/v1/chat/stream'));
  assert.ok(src.includes('/api/v1/chat/message'));
  assert.ok(src.includes('/api/v1/settings/providers'));
  assert.ok(src.includes('ModelConfigModal'));

  // Suggested research actions
  for (const label of [
    'Summarize this paper',
    'Explain methodology',
    'Identify limitations',
    'Extract key findings',
    'Explain an equation or figure',
  ]) {
    assert.ok(src.includes(label), `Missing suggested action: ${label}`);
  }

  // Dark/light contrast preserved
  assert.ok(src.includes("isUser ? 'var(--accent-blue, #2563eb)'"));
});

test('PaperReaderView consumes pendingCitationTarget via handleHighlightEvidence', () => {
  const readerSrc = fs.readFileSync(path.resolve('src/views/PaperReaderView.jsx'), 'utf8');
  assert.ok(readerSrc.includes('pendingCitationTarget'));
  assert.ok(readerSrc.includes('clearPendingCitationTarget'));
  assert.ok(readerSrc.includes('handleHighlightEvidence'));
});
