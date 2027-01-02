import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridge } from './bridge.mjs';

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

// Model a committed, idempotent server independently of transport delivery.
// Cancelling removes both the private pending message and its keyboard.
function fixture() {
  let now = 1_800_000_000_000, allowed = false;
  const permission = { id: 'p', sessionID: 's', action: 'shell', resources: ['private resource'], message: 'private scope' };
  const session = { id: 's', location: { directory: '/work' }, time: {} };
  const calls = [], replies = [], records = new Map(), messages = new Map();
  const hooks = {};
  const ctx = {
    session: {
      get: async () => session, list: async () => ({ data: [session], cursor: {} }),
      context: async () => [], interrupt: async () => { assert.fail('permission cleanup must not interrupt'); },
    },
    permission: {
      list: async () => [permission], get: async () => permission,
      reply: async input => { replies.push(input); },
    },
  };
  const input = {
    ctx, env: {}, instanceID: 'permission-cleanup-epoch', canonicalize: async value => value,
    clock: { now: () => now },
    options: { enabled: true, url: 'https://bot.invalid', apiToken: 'secret', directory: '/work', autoSchedule: false },
    http: async (path, init) => {
      calls.push({ path, body: structuredClone(init.body), signal: init.signal, at: now });
      if (path === '/bridge/requests') {
        const key = JSON.stringify([init.body.client_id, init.body.instance_id, init.body.request_id]);
        let record = records.get(key);
        if (!record) {
          record = { body: structuredClone(init.body), response: { ok: true, id: `opaque-permission-${records.size}`, status: 'pending', expires_at: now / 1000 + 3600 } };
          records.set(key, record);
          messages.set(record.response.id, { text: init.body.text, buttons: ['allow once', 'reject'] });
        }
        assert.deepEqual(init.body, record.body, 'idempotent recovery must preserve the entire original body');
        return hooks.create ? hooks.create(record.response, init) : { ...record.response };
      }
      if (path === '/bridge/cancel') {
        assert([...records.values()].some(record => record.response.id === init.body.id), 'cancel the server-returned opaque id');
        if (hooks.cancel) return hooks.cancel(init);
        messages.delete(init.body.id);
        return { ok: true };
      }
      if (path.startsWith('/bridge/decisions?')) {
        const ids = new URL(path, 'https://bot.invalid').searchParams.get('ids').split(',');
        return { ok: true, decisions: [...records.values()].filter(record => ids.includes(record.response.id)).map(record => ({
          ...record.response, request_id: record.body.request_id, status: allowed ? 'allowed' : 'pending',
        })) };
      }
      if (path.startsWith('/bridge/stall-decisions?')) return { ok: true, decisions: [] };
      return { ok: true };
    },
  };
  return {
    input, ctx, hooks, messages, records, replies,
    creates: () => calls.filter(call => call.path === '/bridge/requests'),
    cancels: () => calls.filter(call => call.path === '/bridge/cancel'),
    advance: value => { now += value; }, allow: () => { allowed = true; },
    externalReply: bridge => bridge.handleEvent({ type: 'permission.replied', data: { sessionID: 's', requestID: 'p' } }),
  };
}
function assertClean(h) {
  assert.equal(h.messages.size, 0, 'no private pending message or permission buttons remain');
  assert.deepEqual(h.replies, [], 'cleanup/recovery must never grant or reject a permission');
  assert.equal(h.records.size, 1, 'cleanup never creates a replacement server request');
  assert(h.cancels().length > 0);
  assert(h.cancels().every(call => call.body.id === 'opaque-permission-0'));
}

for (const invalidation of ['external reply', 'shutdown']) {
  test(`committed permission with lost response is recovered only to cancel after ${invalidation}`, async t => {
    const h = fixture();
    h.hooks.create = () => { throw Error('response lost after commit'); };
    const bridge = await createBridge(h.input); t.after(() => bridge.stop());
    await bridge.start();
    assert.equal(h.creates().length, 1);
    assert.equal(h.messages.size, 1, 'server committed before delivery failed');
    const original = structuredClone(h.creates()[0].body);
    h.hooks.create = undefined; h.allow();
    if (invalidation === 'shutdown') await bridge.stop();
    else { await h.externalReply(bridge); await bridge.tick(); }
    assert.equal(h.creates().length, 2);
    assert.deepEqual(h.creates()[1].body, original);
    assertClean(h);
    await bridge.tick(); await bridge.stop();
    assert.equal(h.creates().length, 2);
    assertClean(h);
  });
}

test('shutdown recovers a committed in-flight creation that rejects on abort', async t => {
  const h = fixture(), entered = deferred();
  h.hooks.create = (_response, { signal }) => {
    h.hooks.create = undefined;
    entered.resolve();
    return new Promise((_resolve, reject) => {
      signal.addEventListener('abort', () => reject(Error('aborted after commit')), { once: true });
    });
  };
  const bridge = await createBridge(h.input); t.after(() => bridge.stop());
  const starting = bridge.start(); await entered.promise;
  const original = structuredClone(h.creates()[0].body);
  await bridge.stop(); await starting;
  assert.equal(h.creates().length, 2);
  assert(h.creates()[0].signal.aborted);
  assert.deepEqual(h.creates()[1].body, original);
  assertClean(h);
});

for (const invalidation of ['external reply', 'shutdown', 'shutdown budget expiry']) {
  test(`late permission creation success after ${invalidation} cancels its exact opaque id`, async t => {
    if (invalidation === 'shutdown budget expiry') t.mock.timers.enable({ apis: ['setTimeout'] });
    const h = fixture(), entered = deferred(), delivery = deferred();
    h.hooks.create = response => { entered.resolve(); return delivery.promise.then(() => response); };
    const bridge = await createBridge(h.input);
    t.after(async () => { delivery.resolve(); await bridge.stop(); });
    const starting = bridge.start(); await entered.promise;
    h.allow();
    const invalidated = invalidation === 'external reply' ? h.externalReply(bridge) : bridge.stop();
    if (invalidation === 'shutdown budget expiry') {
      t.mock.timers.tick(5000); await invalidated;
      assert.equal(h.messages.size, 1, 'transport still has not returned the committed id');
    }
    delivery.resolve(); await starting; await invalidated;
    assert.equal(h.creates().length, 1, 'a late success does not need recovery or a new request');
    assertClean(h);
    await bridge.tick(); await bridge.stop(); assertClean(h);
  });
}

test('invalidated unknown id has at most two recovery attempts with backoff, never restarted by shutdown', async t => {
  const h = fixture();
  h.hooks.create = () => { throw Error('response lost after commit'); };
  const bridge = await createBridge(h.input); t.after(() => bridge.stop());
  await bridge.start(); await h.externalReply(bridge); h.allow();
  await bridge.tick(); assert.equal(h.creates().length, 2);
  await bridge.tick(); h.advance(4999); await bridge.tick(); assert.equal(h.creates().length, 2);
  h.advance(1); await bridge.tick(); assert.equal(h.creates().length, 3);
  h.advance(10_000); await bridge.tick(); await bridge.tick();
  await bridge.stop(); await bridge.stop(); await bridge.tick();
  assert.equal(h.creates().length, 3, 'one initial attempt plus two recovery attempts total');
  assert(h.creates().every(call => JSON.stringify(call.body) === JSON.stringify(h.creates()[0].body)));
  assert.equal(h.records.size, 1);
  assert.deepEqual(h.replies, []);
  assert.equal(h.cancels().length, 0, 'an unknown id cannot be guessed for cancellation');
});

test('known cancellation has at most three attempts with backoff and is not requeued at shutdown', async t => {
  const h = fixture();
  h.hooks.cancel = ({ body }) => {
    h.messages.delete(body.id); // Commit cancellation, then lose its acknowledgement.
    throw Error('cancel response lost');
  };
  const bridge = await createBridge(h.input); t.after(() => bridge.stop());
  await bridge.start(); h.allow(); await h.externalReply(bridge);
  assert.equal(h.cancels().length, 1);
  await bridge.tick(); h.advance(4999); await bridge.tick(); assert.equal(h.cancels().length, 1);
  h.advance(1); await bridge.tick(); assert.equal(h.cancels().length, 2);
  h.advance(9999); await bridge.tick(); assert.equal(h.cancels().length, 2);
  h.advance(1); await bridge.tick(); assert.equal(h.cancels().length, 3);
  h.advance(20_000); await bridge.tick(); await bridge.stop(); await bridge.stop();
  assert.equal(h.cancels().length, 3, 'exhausted cancellation must not restart during shutdown');
  assert.equal(h.creates().length, 1);
  assert.deepEqual(h.cancels().map(call => call.at - h.cancels()[0].at), [0, 5000, 15_000]);
  assertClean(h);
});

test('SDK queue wait and cancellation share one five-second shutdown budget', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = fixture(), sdkEntered = deferred(), sdkRelease = deferred(), cancelEntered = deferred();
  const bridge = await createBridge(h.input);
  t.after(async () => { sdkRelease.resolve({ data: [], cursor: {} }); await bridge.stop(); });
  await bridge.start();
  h.ctx.session.list = () => { sdkEntered.resolve(); return sdkRelease.promise; }; // Deliberately ignores abort.
  const ticking = bridge.tick(); await sdkEntered.promise;
  let cleanupSignal, stopped = false;
  h.hooks.cancel = ({ signal }) => {
    cleanupSignal = signal; cancelEntered.resolve();
    return new Promise((_resolve, reject) => signal.addEventListener('abort', () => reject(Error('budget expired')), { once: true }));
  };
  const stopping = bridge.stop().then(() => { stopped = true; });
  t.mock.timers.tick(3000);
  assert.equal(stopped, false, 'stop initially waits for the abort-ignoring SDK');
  sdkRelease.resolve({ data: [], cursor: {} }); await ticking; await cancelEntered.promise;
  t.mock.timers.tick(1999); await Promise.resolve(); assert.equal(stopped, false);
  t.mock.timers.tick(1); await stopping;
  assert(cleanupSignal.aborted, 'cleanup receives only the remaining shared budget, not another five seconds');
  assert.equal(h.cancels().length, 1);
  assert.deepEqual(h.replies, []);
});

test('shutdown returns within its budget even if the SDK never observes abort', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = fixture(), entered = deferred(), release = deferred();
  const bridge = await createBridge(h.input);
  t.after(async () => { release.resolve({ data: [], cursor: {} }); await bridge.stop(); });
  await bridge.start();
  h.ctx.session.list = () => { entered.resolve(); return release.promise; };
  const ticking = bridge.tick(); await entered.promise;
  let stopped = false;
  const stopping = bridge.stop().then(() => { stopped = true; });
  t.mock.timers.tick(4999); await Promise.resolve(); assert.equal(stopped, false);
  t.mock.timers.tick(1); await stopping;
  assert.equal(stopped, true);
  release.resolve({ data: [], cursor: {} }); await ticking;
  assert.equal(h.creates().length, 1);
  assert.deepEqual(h.replies, []);
});
