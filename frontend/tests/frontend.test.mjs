import test from 'node:test';
import assert from 'node:assert/strict';
import { DataSet } from 'vis-data';
import { syncVisDataSet } from '../src/utils/visDataSync.js';

test('syncVisDataSet adds, updates in place, and removes stale items without recreating DataSet', () => {
  const ds = new DataSet([
    { id: 'n1', label: 'Paper A', color: '#ffffff' },
    { id: 'n2', label: 'Paper B', color: '#ffffff' },
  ]);

  syncVisDataSet(ds, [
    { id: 'n1', label: 'Paper A (Dark)', color: '#1c1917' },
    { id: 'n3', label: 'Method X', color: '#064e3b' },
  ]);

  assert.deepEqual(ds.getIds().sort(), ['n1', 'n3']);
  assert.equal(ds.get('n1').color, '#1c1917');
  assert.equal(ds.get('n2'), null);
  assert.equal(ds.get('n3').label, 'Method X');
});

test('syncVisDataSet handles empty list safely', () => {
  const ds = new DataSet([{ id: 'e1', from: 'a', to: 'b' }]);
  syncVisDataSet(ds, []);
  assert.deepEqual(ds.getIds(), []);
});
