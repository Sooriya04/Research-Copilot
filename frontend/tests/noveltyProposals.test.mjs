import test from 'node:test';
import assert from 'node:assert/strict';

import {
  PROPOSAL_SECTION_ORDER,
  PROPOSAL_SECTION_TITLES,
  PROPOSAL_UI_COPY,
  PROPOSAL_ERROR_COPY,
  MAX_SECTION_TEXT_CHARS,
  MAX_LIST_ITEMS,
  canDevelopIdea,
  getDevelopButtonLabel,
  decideEntryAction,
  createInitialProposalState,
  applyProposalSseEvent,
  resolveGroundingChips,
  mapWarningText,
  collectProposalWarnings,
  getSourceTagMeta,
  formatProposalStaleReasons,
  buildVersionOptions,
  createEditDraft,
  computeDirtySections,
  validateEditDraft,
  buildEditPayload,
  formatProposalMarkdownClient,
  slugifyFilename,
  pollProposalUntilReady,
  mapProposalError,
} from '../src/utils/noveltyProposals.js';

test('button enable rules and entry-point decision helper', () => {
  assert.equal(canDevelopIdea({ check_status: 'done' }, false), true);
  assert.equal(canDevelopIdea({ check_status: 'failed' }, false), true);
  assert.equal(canDevelopIdea({ check_status: 'skipped' }, false), true);
  assert.equal(canDevelopIdea({ check_status: 'pending' }, false), false);
  assert.equal(canDevelopIdea({ check_status: 'running' }, false), false);
  assert.equal(canDevelopIdea({ check_status: 'done' }, true), false);

  assert.equal(getDevelopButtonLabel(false), 'Develop into proposal');
  assert.equal(getDevelopButtonLabel(true), 'View proposal');

  assert.equal(decideEntryAction({ record: { version: 1 } }), 'show');
  assert.equal(decideEntryAction({ notFound: true }), 'expand');
  assert.equal(decideEntryAction({ busy: true }), 'poll');
  assert.equal(decideEntryAction({ unavailable: true }), 'unavailable');
});

test('expansion stream reducer: status -> sections -> result -> done', () => {
  let st = createInitialProposalState();
  st = applyProposalSseEvent(st, 'status', { stage: 'building_context' });
  assert.equal(st.phase, 'generating');
  assert.equal(st.stage, 'building_context');

  for (const key of ['problem_statement', 'motivation', 'datasets']) {
    st = applyProposalSseEvent(st, 'section', {
      key,
      content: key === 'datasets' ? { items: [{ name: 'GSM8K', source: 'suggested' }] } : { text: `Text for ${key}` },
      grounding: [{ paper: 'P1', field: 'limitations' }],
      warnings: [],
    });
  }
  assert.equal(st.streamedKeys.length, 3);
  assert.equal(st.proposal.sections.problem_statement.text, 'Text for problem_statement');
  assert.equal(st.proposal.sections.datasets.items[0].name, 'GSM8K');

  st = applyProposalSseEvent(st, 'result', {
    version: 2,
    status: 'done',
    source: 'generated',
    model: 'm1',
    proposal: { title: 'Final', sections: { problem_statement: { text: 'Verified' } }, warnings: [] },
  });
  assert.equal(st.phase, 'ready');
  assert.equal(st.version, 2);
  assert.equal(st.proposal.sections.problem_statement.text, 'Verified');

  st = applyProposalSseEvent(st, 'done', { status: 'done', version: 2 });
  assert.equal(st.phase, 'ready');
  assert.equal(st.status, 'done');
});

test('section order, titles, grounding chips, source tags, warnings, stale reasons', () => {
  assert.equal(PROPOSAL_SECTION_ORDER.length, 12);
  assert.equal(PROPOSAL_SECTION_TITLES.problem_statement, 'Problem');
  assert.equal(PROPOSAL_SECTION_TITLES.difference_from_prior_art, 'How it differs from prior work');

  const idea = {
    card: { refs: [{ paper_index: 2, paper_title: 'EfficientQAT' }] },
    verdict: { closest: [{ title: 'SlimSAE: Pruning Dead Latents', url: 'https://arxiv.org/abs/2502.00022' }] },
  };
  const chips = resolveGroundingChips(
    [{ paper: 'P2', field: 'limitations' }, { prior_art: 'SlimSAE' }, { paper: 'P9', field: 'results' }],
    idea
  );
  assert.equal(chips[0].kind, 'paper');
  assert.equal(chips[0].label, 'P2 · Limitations');
  assert.match(chips[0].tooltip, /EfficientQAT/);
  assert.equal(chips[1].kind, 'prior_art');
  assert.equal(chips[1].href, 'https://arxiv.org/abs/2502.00022');
  assert.equal(chips[2].kind, 'unknown');
  assert.equal(chips[2].href, null);

  assert.equal(getSourceTagMeta('paper').label, 'From the papers');
  assert.equal(getSourceTagMeta('suggested').suggested, true);

  assert.equal(
    mapWarningText('contains novelty claim'),
    "This text makes a claim of newness that the literature check can't back up."
  );
  assert.match(mapWarningText('removed unsupported number'), /Expected outcomes/);
  assert.equal(
    collectProposalWarnings({ warnings: ['contains novelty claim'], sections: { datasets: { warnings: ['retagged to suggested'] } } }).length,
    2
  );

  const stale = formatProposalStaleReasons([{ field: 'limitations', reason: 'changed' }, { kind: 'verdict' }]);
  assert.deepEqual(stale, ['Limitations (changed)', 'Literature check verdict changed.']);
});

test('version selector view-model and edit state machine', () => {
  const vm = buildVersionOptions(
    [
      { version: 1, source: 'generated', status: 'done', created_at: new Date(Date.now() - 3600000).toISOString() },
      { version: 2, source: 'edited', status: 'done', created_at: new Date(Date.now() - 120000).toISOString() },
    ],
    1
  );
  assert.equal(vm.latestVersion, 2);
  assert.equal(vm.isOlderVersion, true);
  assert.equal(vm.options[0].version, 2);
  assert.match(vm.options[0].label, /Version 2 · edited/);

  const orig = createEditDraft({
    sections: {
      problem_statement: { text: 'Original problem' },
      datasets: { items: [{ name: 'GSM8K', source: 'paper', note: 'math' }] },
    },
  });
  const next = createEditDraft({
    sections: {
      problem_statement: { text: 'Updated problem' },
      datasets: {
        items: [
          { name: 'GSM8K', source: 'paper', note: 'math' },
          { name: 'MMLU', source: 'suggested', note: 'broad' },
        ],
      },
    },
  });
  const dirty = computeDirtySections(orig, next);
  assert.deepEqual(dirty, ['problem_statement', 'datasets']);
  assert.deepEqual(validateEditDraft(next, dirty), {});

  const payload = buildEditPayload(next, dirty, 2);
  assert.equal(payload.base_version, 2);
  assert.deepEqual(Object.keys(payload.sections), ['problem_statement', 'datasets']);
  assert.equal(payload.sections.datasets.items[1].source, 'suggested');

  // Length and item cap validation
  const bad = {
    problem_statement: { text: 'x'.repeat(MAX_SECTION_TEXT_CHARS + 1) },
    datasets: { items: Array.from({ length: MAX_LIST_ITEMS + 1 }, (_, i) => ({ name: `D${i}` })) },
  };
  const errs = validateEditDraft(bad, ['problem_statement', 'datasets']);
  assert.ok(errs.problem_statement);
  assert.ok(errs.datasets);
});

test('markdown formatter matches backend structure and slugifyFilename', () => {
  const md = formatProposalMarkdownClient(
    {
      title: 'Adaptive Rank LoRA',
      summary: 'Reallocate ranks dynamically.',
      prior_art_note: 'No close match found.',
      sections: {
        proposed_method: {
          text: '1. Step one with $x^2$.\n2. Step two.',
          grounding: [{ paper: 'P1', field: 'algorithms' }],
        },
        datasets: {
          items: [{ name: 'A|B Dataset', source: 'paper', note: 'split 1|2' }],
        },
      },
    },
    {
      closestPapers: [{ title: 'SlimSAE', year: 2025, label: 'same_idea', url: 'https://arxiv.org/abs/2502.00022', differs: 'Llama-3 only' }],
      model: 'gpt-4o',
      createdAt: '2026-12-28T00:00:00Z',
      version: 3,
    }
  );
  assert.match(md, /# Adaptive Rank LoRA/);
  assert.match(md, /> \*\*Prior-art check:\*\* No close match found\./);
  assert.match(md, /## Proposed Method\n1\. Step one with \$x\^2\$\./);
  assert.match(md, /\(P1 · Algorithms\)/);
  assert.match(md, /A\\\|B Dataset/);
  assert.match(md, /## Closest Prior Art/);
  assert.match(md, /\[SlimSAE\]\(https:\/\/arxiv\.org\/abs\/2502\.00022\)/);
  assert.match(md, /\*Generated 2026-12-28 · model: gpt-4o · v3\*/);

  assert.equal(slugifyFilename('Adaptive Rank: LoRA (v2)!', 3), 'adaptive-rank-lora-v2-v3.md');
});

test('polling stops when record arrives and error copy has no novelty claim words', async () => {
  let n = 0;
  const res = await pollProposalUntilReady('r1', 'i1', {
    intervalMs: 1,
    sleepFn: async () => {},
    fetchFn: async () => {
      n += 1;
      return n >= 2 ? { record: { version: 1, status: 'done' } } : { notFound: true };
    },
  });
  assert.equal(res.stoppedReason, 'ready');
  assert.equal(n, 2);

  assert.equal(mapProposalError('', '', 409).code, 'busy');
  assert.equal(mapProposalError('bad_key').action, 'configure');

  const uiStrings = [
    ...Object.values(PROPOSAL_SECTION_TITLES),
    ...Object.values(PROPOSAL_UI_COPY),
    ...Object.values(PROPOSAL_ERROR_COPY).flatMap((e) => [e.message, e.actionLabel]),
  ];
  for (const s of uiStrings) {
    assert.equal(/\bnovel(?:ty)?\b/i.test(s), false, `Forbidden word in proposal UI copy: ${s}`);
  }
});
