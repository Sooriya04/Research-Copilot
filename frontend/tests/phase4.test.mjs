import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  normalizeChatCitations,
  getChatThreadsKey,
  createChatThread,
  loadChatThreads,
  saveChatThreads,
  renameChatThread,
  deleteChatThread,
  saveChatHistory,
  loadChatHistory,
} from '../src/utils/researchState.js';

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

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

test('Multi-conversation persistence: create, rename, delete, reload, and isolate per workspace', () => {
  const storage = createMemoryStorage();
  const t1 = createChatThread('Thread 1', [{ id: 'u1', role: 'user', content: 'Hello WS A' }]);
  const t2 = createChatThread('Thread 2', [{ id: 'u2', role: 'user', content: 'Second WS A' }]);

  saveChatThreads('ws-a', [t1, t2], storage, t2.id);
  assert.equal(getChatThreadsKey('ws-a'), 'rc_chat_threads_ws-a');
  // Legacy mirror updated for OverviewView Recent Conversations
  assert.deepEqual(loadChatHistory('ws-a', storage, () => []), t2.messages);

  const reloadedA = loadChatThreads('ws-a', storage);
  assert.equal(reloadedA.length, 2);
  assert.equal(reloadedA[0].title, 'Thread 1');

  const renamed = renameChatThread(reloadedA, t1.id, 'Attention Analysis');
  assert.equal(renamed.find((t) => t.id === t1.id).title, 'Attention Analysis');

  const afterDelete = deleteChatThread(renamed, t2.id);
  assert.equal(afterDelete.length, 1);
  assert.equal(afterDelete[0].id, t1.id);

  // Workspace isolation
  const wsB = [createChatThread('WS B Thread', [{ id: 'ub', role: 'user', content: 'Only in B' }])];
  saveChatThreads('ws-b', wsB, storage, wsB[0].id);
  assert.equal(loadChatThreads('ws-b', storage)[0].messages[0].content, 'Only in B');
  assert.equal(loadChatThreads('ws-a', storage)[0].messages[0].content, 'Hello WS A');
});

test('loadChatThreads migrates legacy single-thread rc_chat_history_* seamlessly', () => {
  const storage = createMemoryStorage();
  saveChatHistory('legacy-ws', [{ id: 'u1', role: 'user', content: 'Explain FlashAttention' }], storage);

  const migrated = loadChatThreads('legacy-ws', storage);
  assert.equal(migrated.length, 1);
  assert.equal(migrated[0].title, 'Explain FlashAttention');
  assert.equal(migrated[0].messages.length, 1);
});

test('ChatView composes modular chat components with stop, retry, citations, streaming, and persistence', () => {
  const chatSrc = fs.readFileSync(path.resolve('src/views/ChatView.jsx'), 'utf8');
  for (const comp of ['ChatSidebar', 'ChatHeader', 'ChatMessageList', 'ChatComposer']) {
    assert.ok(chatSrc.includes(comp), `ChatView must compose ${comp}`);
  }
  assert.ok(chatSrc.includes('AbortController'));
  assert.ok(chatSrc.includes('handleStop'));
  assert.ok(chatSrc.includes('handleRegenerate'));
  assert.ok(chatSrc.includes('loadedWsKeyRef'));
  const streamSrc = fs.readFileSync(path.resolve('src/components/chat/streamClient.js'), 'utf8');
  assert.ok(chatSrc.includes('sendChatWithStreamFallback'));
  assert.ok(streamSrc.includes('/api/v1/chat/stream'));
  assert.ok(streamSrc.includes('/api/v1/chat/message'));
  assert.ok(chatSrc.includes('/api/v1/settings/providers'));
  assert.ok(chatSrc.includes('ModelConfigModal'));
  assert.ok(chatSrc.includes('EvidenceInspectionPanel'));
  assert.ok(chatSrc.includes('navigateToCitation'));
  assert.ok(!chatSrc.includes('enrichPaperGrounding'));

  const sidebarSrc = fs.readFileSync(path.resolve('src/components/chat/ChatSidebar.jsx'), 'utf8');
  assert.ok(sidebarSrc.includes('Today'));
  assert.ok(sidebarSrc.includes('New chat'));

  const ctxSrc = fs.readFileSync(path.resolve('src/components/chat/ContextChip.jsx'), 'utf8');
  assert.ok(ctxSrc.includes('multi-paper RAG not yet supported'));

  const msgSrc = fs.readFileSync(path.resolve('src/components/chat/ChatMessage.jsx'), 'utf8');
  assert.ok(msgSrc.includes('rc-chat-sources-toggle'));
  assert.ok(msgSrc.includes('onPaperCitationClick'));
  assert.ok(msgSrc.includes('rc-chat-user-bubble'));

  const listSrc = fs.readFileSync(path.resolve('src/components/chat/ChatMessageList.jsx'), 'utf8');
  assert.ok(listSrc.includes('shouldStickToBottomRef'));

  const composerSrc = fs.readFileSync(path.resolve('src/components/chat/ChatComposer.jsx'), 'utf8');
  assert.ok(composerSrc.includes('Shift+Enter'));
  assert.ok(composerSrc.includes('onStop'));
});

test('PaperReaderView consumes pendingCitationTarget via handleHighlightEvidence', () => {
  const readerSrc = fs.readFileSync(path.resolve('src/views/PaperReaderView.jsx'), 'utf8');
  assert.ok(readerSrc.includes('pendingCitationTarget'));
  assert.ok(readerSrc.includes('clearPendingCitationTarget'));
  assert.ok(readerSrc.includes('handleHighlightEvidence'));
});
