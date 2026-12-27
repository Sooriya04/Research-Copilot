import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

const NOV_DIR = path.resolve('src/views/novelty');

describe('Novelty Studio cleanup guards', () => {
  it('has no multi-model UI or fake stage rail', () => {
    const cfg = fs.readFileSync(path.join(NOV_DIR, 'AnalysisConfigBar.jsx'), 'utf8');
    const hook = fs.readFileSync(path.join(NOV_DIR, 'useNoveltyWorkspace.js'), 'utf8');
    const exec = fs.readFileSync(path.join(NOV_DIR, 'AnalysisExecutionBar.jsx'), 'utf8');
    const consts = fs.readFileSync(path.join(NOV_DIR, 'noveltyConstants.js'), 'utf8');

    assert.doesNotMatch(cfg, /multi_model|Multi-Model|providers_run/);
    assert.doesNotMatch(hook, /setActiveStageIdx|stageTimer|900/);
    assert.doesNotMatch(consts, /PIPELINE_STAGES/);
    assert.doesNotMatch(exec, /nov-stage-rail|PIPELINE_STAGES/);
  });

  it('uses honest elapsed timer and AbortController cancel', () => {
    const hook = fs.readFileSync(path.join(NOV_DIR, 'useNoveltyWorkspace.js'), 'utf8');
    const exec = fs.readFileSync(path.join(NOV_DIR, 'AnalysisExecutionBar.jsx'), 'utf8');

    assert.match(hook, /new AbortController\(\)/);
    assert.match(hook, /cancelAnalysis/);
    assert.match(hook, /rc_chat_provider/);
    assert.match(exec, /Analyzing…/);
    assert.match(exec, /Cancel/);
  });

  it('has no hardcoded confidence or quality score displays in proposal cards/drawer', () => {
    const card = fs.readFileSync(path.join(NOV_DIR, 'ProposalCard.jsx'), 'utf8');
    const drawer = fs.readFileSync(path.join(NOV_DIR, 'ProposalDetailDrawer.jsx'), 'utf8');

    assert.doesNotMatch(card, /confidence_score|quality_assessment/);
    assert.doesNotMatch(drawer, /confidence_score|quality_assessment/);
  });
});
