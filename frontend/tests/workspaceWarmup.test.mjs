import { describe, it, beforeEach } from 'node:test';
import assert from 'node:assert/strict';

import {
  activateWorkspace,
  createWarmupScheduler,
  normalizeWarmupResponse,
  isWarmupApiAvailable,
  resetWarmupApiAvailability,
  isWorkspaceDeactivated,
} from '../src/utils/workspaceWarmup.js';

function makeClock(start = 1000) {
  let t = start;
  return {
    now: () => t,
    advance: (ms) => {
      t += ms;
    },
  };
}

function makeFakeTimers() {
  let nextId = 1;
  const tasks = new Map();
  return {
    setTimeoutFn: (fn) => {
      const id = nextId++;
      tasks.set(id, fn);
      return id;
    },
    clearTimeoutFn: (id) => {
      tasks.delete(id);
    },
    flushAll: async () => {
      const fns = Array.from(tasks.values());
      tasks.clear();
      for (const fn of fns) fn();
      await new Promise((r) => setImmediate(r));
    },
    pendingCount: () => tasks.size,
  };
}

describe('workspaceWarmup', () => {
  beforeEach(() => {
    resetWarmupApiAvailability();
    delete globalThis.__RC_CHAT_MOCK__;
  });

  it('normalizeWarmupResponse tolerates missing and snake/camel fields', () => {
    assert.deepEqual(normalizeWarmupResponse(null), {
      ok: true,
      warming: 0,
      papersTotal: 0,
      skippedNotIngested: 0,
    });
    assert.deepEqual(
      normalizeWarmupResponse({ warming: 3, papers_total: 5, skipped_not_ingested: 2 }),
      { ok: true, warming: 3, papersTotal: 5, skippedNotIngested: 2 }
    );
    assert.deepEqual(
      normalizeWarmupResponse({ warming: -1, papersTotal: '4', skippedNotIngested: 'bad' }),
      { ok: true, warming: 0, papersTotal: 4, skippedNotIngested: 0 }
    );
  });

  it('activateWorkspace returns mock payload in VITE_CHAT_MOCK mode', async () => {
    globalThis.__RC_CHAT_MOCK__ = true;
    const res = await activateWorkspace('ws-1');
    assert.deepEqual(res, { ok: true, warming: 3, papersTotal: 5, skippedNotIngested: 2 });
  });

  it('isWorkspaceDeactivated checks rc_workspace_deactivated flag', () => {
    assert.equal(isWorkspaceDeactivated({ getItem: () => 'true' }), true);
    assert.equal(isWorkspaceDeactivated({ getItem: () => 'false' }), false);
    assert.equal(isWorkspaceDeactivated({ getItem: () => null }), false);
  });

  it('scheduler debounces rapid calls and keeps only the latest workspace id', async () => {
    const calls = [];
    const timers = makeFakeTimers();
    const clock = makeClock();
    const sched = createWarmupScheduler({
      activate: async (id) => {
        calls.push(id);
        return { ok: true, warming: 1, papersTotal: 1, skippedNotIngested: 0 };
      },
      now: clock.now,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isDeactivated: () => false,
    });

    sched.schedule('ws-a');
    sched.schedule('ws-b');
    sched.schedule('ws-c');
    assert.equal(timers.pendingCount(), 1);
    assert.deepEqual(calls, []);

    await timers.flushAll();
    assert.deepEqual(calls, ['ws-c']);
  });

  it('scheduler de-duplicates same workspace within 5 minutes and respects re-render', async () => {
    const calls = [];
    const timers = makeFakeTimers();
    const clock = makeClock();
    const sched = createWarmupScheduler({
      activate: async (id) => {
        calls.push(id);
        return { ok: true, warming: 2, papersTotal: 2, skippedNotIngested: 0 };
      },
      now: clock.now,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isDeactivated: () => false,
    });

    sched.schedule('ws-1');
    await timers.flushAll();
    assert.deepEqual(calls, ['ws-1']);

    // Same id within 5 minutes -> skipped (no re-send on re-render)
    clock.advance(60_000);
    sched.schedule('ws-1');
    assert.equal(timers.pendingCount(), 0);
    await timers.flushAll();
    assert.deepEqual(calls, ['ws-1']);

    // After 5 minutes -> allowed again
    clock.advance(5 * 60_000);
    sched.schedule('ws-1');
    await timers.flushAll();
    assert.deepEqual(calls, ['ws-1', 'ws-1']);
  });

  it('force bypasses 5-minute dedupe but enforces 60-second cooldown', async () => {
    const calls = [];
    const timers = makeFakeTimers();
    const clock = makeClock();
    const sched = createWarmupScheduler({
      activate: async (id) => {
        calls.push(id);
        return { ok: true, warming: 1, papersTotal: 1, skippedNotIngested: 0 };
      },
      now: clock.now,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isDeactivated: () => false,
    });

    sched.schedule('ws-1');
    await timers.flushAll();
    assert.equal(calls.length, 1);

    // Force immediately bypasses 5-min dedupe
    clock.advance(5_000);
    sched.schedule('ws-1', { force: true });
    await timers.flushAll();
    assert.equal(calls.length, 2);

    // Second force within 60s is throttled
    clock.advance(30_000);
    sched.schedule('ws-1', { force: true });
    assert.equal(timers.pendingCount(), 0);
    await timers.flushAll();
    assert.equal(calls.length, 2);

    // After 60s force succeeds again
    clock.advance(35_000);
    sched.schedule('ws-1', { force: true });
    await timers.flushAll();
    assert.equal(calls.length, 3);
  });

  it('ignores stale responses when superseded by a newer request', async () => {
    const resolvers = {};
    const timers = makeFakeTimers();
    const clock = makeClock();
    const sched = createWarmupScheduler({
      activate: (id) =>
        new Promise((resolve) => {
          resolvers[id] = resolve;
        }),
      now: clock.now,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isDeactivated: () => false,
    });

    sched.schedule('ws-old');
    await timers.flushAll();

    sched.schedule('ws-new');
    await timers.flushAll();

    // New finishes first
    resolvers['ws-new']({ ok: true, warming: 2, papersTotal: 4, skippedNotIngested: 2 });
    await new Promise((r) => setImmediate(r));
    assert.equal(sched.getStatus().lastActivatedId, 'ws-new');

    // Old finishes later — must NOT overwrite state
    resolvers['ws-old']({ ok: true, warming: 9, papersTotal: 9, skippedNotIngested: 0 });
    await new Promise((r) => setImmediate(r));
    assert.equal(sched.getStatus().lastActivatedId, 'ws-new');
    assert.equal(sched.getStatus().lastResult.warming, 2);
  });

  it('does not call activate when workspace is deactivated', async () => {
    let called = 0;
    const timers = makeFakeTimers();
    const sched = createWarmupScheduler({
      activate: async () => {
        called += 1;
        return { ok: true, warming: 1, papersTotal: 1, skippedNotIngested: 0 };
      },
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      isDeactivated: () => true,
    });

    sched.schedule('ws-1');
    sched.schedule('ws-1', { force: true });
    await timers.flushAll();
    assert.equal(called, 0);
  });

  it('disables for the session on 404 or network failure without retrying', async () => {
    let fetchCalls = 0;
    const res404 = await activateWorkspace('ws-1', {
      fetchFn: async () => {
        fetchCalls += 1;
        return { ok: false, status: 404 };
      },
    });
    assert.equal(res404, null);
    assert.equal(isWarmupApiAvailable(), false);
    assert.equal(fetchCalls, 1);

    // Subsequent call does not even invoke fetch
    const res2 = await activateWorkspace('ws-2', {
      fetchFn: async () => {
        fetchCalls += 1;
        return { ok: true, status: 202, json: async () => ({}) };
      },
    });
    assert.equal(res2, null);
    assert.equal(fetchCalls, 1);

    // Reset and test network error
    resetWarmupApiAvailability();
    let netCalls = 0;
    const resNet = await activateWorkspace('ws-3', {
      fetchFn: async () => {
        netCalls += 1;
        throw new TypeError('Failed to fetch');
      },
    });
    assert.equal(resNet, null);
    assert.equal(isWarmupApiAvailable(), false);
    assert.equal(netCalls, 1);
  });
});
