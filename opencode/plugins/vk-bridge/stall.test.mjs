import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridge } from './bridge.mjs';

const MINUTE = 60_000, HOUR = 60 * MINUTE;
function fixture() {
  let now = 1_800_000_000_000, decisions = [], permissionDecisions = [], failCreate = false;
  const calls = [], interrupts = [], replies = [], pending = [], controls = new Map();
  const session = { id: 's', location: { directory: '/work' }, time: {} };
  const ctx = {
    session: {
      list: async () => ({ data: [session], cursor: {} }), get: async () => session,
      context: async () => [{ id: 'u', type: 'user' }, { id: 'v', type: 'user' }],
      interrupt: async input => { interrupts.push(input); return { interrupted: true }; },
    },
    permission: {
      list: async () => [...pending], get: async ({ requestID }) => pending.find(p => p.id === requestID),
      reply: async input => { replies.push(input); pending.splice(pending.findIndex(p => p.id === input.requestID), 1); },
    },
  };
  const input = { ctx, env: {}, instanceID: 'epoch', canonicalize: async p => p, clock: { now: () => now },
    options: { enabled: true, url: 'https://bot.invalid', apiToken: 'secret', directory: '/work', autoSchedule: false },
    http: async (path, init) => {
      calls.push({ path, ...init });
      if (path === '/bridge/stalls') {
        if (!controls.has(init.body.request_id)) controls.set(init.body.request_id, { ok: true, id: `opaque-${controls.size}`, status: 'pending', expires_at: now / 1000 + 3600 });
        if (failCreate) throw Error('ambiguous create');
        return controls.get(init.body.request_id);
      }
      if (path.startsWith('/bridge/stall-decisions?')) return { ok: true, decisions };
      if (path.startsWith('/bridge/decisions?')) return { ok: true, decisions: permissionDecisions };
      if (path === '/bridge/requests') return { ok: true, id: `permission-${init.body.request_id}`, status: 'pending', expires_at: now / 1000 + 3600 };
      return { ok: true };
    },
  };
  let eventID = 0;
  const event = (type, data = {}) => ({ id: `event-${++eventID}`, type, data: { sessionID: 's', ...data } });
  const creates = () => calls.filter(c => c.path === '/bridge/stalls');
  const decide = (status, extra = {}) => {
    const c = creates().at(-1); assert(c, 'stall control must be forwarded');
    decisions = [{ ...controls.get(c.body.request_id), request_id: c.body.request_id, status, ...extra }];
  };
  return { input, ctx, calls, interrupts, replies, pending, session, event, creates, decide,
    advance: n => { now += n; }, failCreate: value => { failCreate = value; },
    setDecisions: value => { decisions = value; },
    allowPermission: id => { permissionDecisions = [{ id: `permission-${id}`, request_id: id, status: 'allowed', expires_at: now / 1000 + 3600 }]; },
  };
}
async function stalled(h) {
  const b = await createBridge(h.input); await b.start();
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' }));
  h.advance(30 * MINUTE); await b.tick();
  assert.equal(h.creates().length, 1, '30-minute stall creates a separate keyboard binding');
  return b;
}

test('stall wait snoozes one hour from acceptance, then uses a fresh binding', async () => {
  const h = fixture(); const b = await stalled(h);
  assert.match(h.creates()[0].body.text, /does not pause/i);
  assert(!h.calls.some(c => c.path === '/bridge/report'));
  h.advance(10 * MINUTE); h.decide('wait'); await b.tick();
  assert(h.calls.some(c => c.path === '/bridge/stall-cancel'));
  h.advance(HOUR - 1); await b.tick(); assert.equal(h.creates().length, 1);
  h.advance(1); await b.tick(); assert.equal(h.creates().length, 2);
  assert.notEqual(h.creates()[0].body.request_id, h.creates()[1].body.request_id);
  assert.equal(h.interrupts.length, 0); await b.stop();
});
test('new permissions bypass stall snooze and keep their own one-hour deadlines', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('wait'); await b.tick();
  h.advance(5 * MINUTE);
  const p = { id: 'p', sessionID: 's', action: 'shell', resources: ['safe'] }; h.pending.push(p);
  await b.handleEvent(h.event('permission.asked', p));
  assert.equal(h.calls.filter(c => c.path === '/bridge/requests').length, 1);
  h.advance(HOUR - 1); await b.tick(); assert.equal(h.replies.length, 0);
  h.advance(1); await b.tick(); assert.deepEqual(h.replies, [{ sessionID: 's', requestID: 'p', decision: 'reject' }]);
  await b.stop();
});
test('successful stop interrupts once and never resumes or replies to permissions', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  await b.tick(); await b.tick(); h.advance(2 * HOUR); await b.tick();
  assert.deepEqual(h.interrupts, [{ sessionID: 's', resume: false }]);
  assert.equal(h.replies.length, 0); assert.equal(h.creates().length, 1); await b.stop();
});
test('stop interrupts only once with resume false, even after ambiguous failure', async () => {
  const h = fixture(); const b = await stalled(h);
  h.ctx.session.interrupt = async input => { h.interrupts.push(input); throw Error('ambiguous'); };
  h.decide('stop'); await b.tick(); await b.tick();
  assert.deepEqual(h.interrupts, [{ sessionID: 's', resume: false }]);
  assert.equal(h.replies.length, 0); await b.stop();
});
for (const status of ['expired', 'cancelled']) test(`${status} unanswered control never stops or repeats`, async () => {
  const h = fixture(); const b = await stalled(h); h.decide(status); await b.tick();
  h.advance(3 * HOUR); await b.tick(); await b.tick();
  assert.equal(h.interrupts.length, 0); assert.equal(h.creates().length, 1); await b.stop();
});
test('local one-hour expiry rejects late stop even if bot extends expiry', async () => {
  const h = fixture(); const b = await stalled(h); h.advance(HOUR);
  h.decide('stop', { expires_at: 1_900_000_000 }); await b.tick();
  assert.equal(h.interrupts.length, 0); assert.equal(h.creates().length, 1); await b.stop();
});
for (const type of ['session.text.delta', 'session.execution.succeeded', 'session.inbox.delivered']) test(`${type} invalidates stale stall controls`, async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  await b.handleEvent(h.event(type, type === 'session.inbox.delivered' ? { inboxID: 'v' } : {}));
  await b.tick(); assert.equal(h.interrupts.length, 0);
  assert(h.calls.some(c => c.path === '/bridge/stall-cancel'));
  h.advance(30 * MINUTE); await b.tick();
  assert.equal(h.creates().length, type === 'session.execution.succeeded' ? 1 : 2); await b.stop();
});
test('real progress clears a wait snooze and starts a normal 30-minute window', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('wait'); await b.tick();
  await b.handleEvent(h.event('session.tool.progress'));
  h.advance(30 * MINUTE - 1); await b.tick(); assert.equal(h.creates().length, 1);
  h.advance(1); await b.tick(); assert.equal(h.creates().length, 2); await b.stop();
});
test('malformed or foreign stall decisions cannot interrupt', async () => {
  const h = fixture(); const b = await stalled(h);
  for (const extra of [{ id: 'foreign' }, { request_id: 'foreign' }, { status: 'allowed' }, { expires_at: 'bad' }]) {
    h.decide('stop', extra); await b.tick(); assert.equal(h.interrupts.length, 0);
  }
  h.setDecisions(null); await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
});
test('moved or child session cannot be interrupted', async () => {
  for (const change of [{ parentID: 'parent' }, { location: { directory: '/elsewhere' } }]) {
    const h = fixture(); const b = await stalled(h); h.decide('stop'); Object.assign(h.session, change);
    await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
  }
});
test('deadline checked after awaited scope lookup immediately before interrupt', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  h.ctx.session.list = async () => ({ data: [], cursor: {} });
  h.ctx.session.get = async () => { h.advance(HOUR); return h.session; };
  await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
});
test('progress arriving during awaited lookup blocks stale interrupt synchronously', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  h.ctx.session.list = async () => ({ data: [], cursor: {} });
  let release, enter; const entered = new Promise(r => { enter = r; });
  h.ctx.session.get = () => { enter(); return new Promise(r => { release = r; }); };
  const tick = b.tick(); await entered;
  const progress = b.handleEvent(h.event('session.text.delta'));
  h.ctx.session.get = async () => h.session; release(h.session);
  await tick; await progress; assert.equal(h.interrupts.length, 0); await b.stop();
});
test('ambiguous creation retries same id and cleanup cancels controls', async () => {
  const h = fixture(); h.failCreate(true); const b = await stalled(h);
  h.advance(5000); h.failCreate(false); await b.tick();
  assert.equal(h.creates().length, 2); assert.equal(h.creates()[0].body.request_id, h.creates()[1].body.request_id);
  await b.stop(); assert(h.calls.some(c => c.path === '/bridge/stall-cancel'));
  h.decide('stop'); await b.tick(); assert.equal(h.interrupts.length, 0);
});
for (const inboxID of ['assistant-message', 'u']) test(`irrelevant inbox ${inboxID} preserves current stall control and monitoring`, async () => {
  const h = fixture(); const b = await stalled(h);
  h.ctx.session.context = async () => [{ id: 'u', type: 'user' }, { id: 'assistant-message', type: 'assistant' }];
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID }));
  assert.equal(h.calls.filter(c => c.path === '/bridge/stall-cancel').length, 0);
  h.decide('wait'); await b.tick(); h.advance(HOUR); await b.tick();
  assert.equal(h.creates().length, 2, 'irrelevant delivery must not disable monitoring');
  await b.stop();
});
test('pending inbox verification blocks stop, then irrelevant delivery restores the same binding', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  h.ctx.session.list = async () => ({ data: [], cursor: {} });
  let releaseScope, enterScope; const scopeEntered = new Promise(r => { enterScope = r; });
  h.ctx.session.get = () => { enterScope(); return new Promise(r => { releaseScope = r; }); };
  const tick = b.tick(); await scopeEntered;
  let releaseContext, enterContext; const contextEntered = new Promise(r => { enterContext = r; });
  h.ctx.session.context = () => { enterContext(); return new Promise(r => { releaseContext = r; }); };
  const inbox = b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' }));
  h.ctx.session.get = async () => h.session; releaseScope(h.session);
  await tick; await contextEntered; assert.equal(h.interrupts.length, 0);
  releaseContext([{ id: 'u', type: 'user' }]); await inbox;
  await b.tick(); assert.deepEqual(h.interrupts, [{ sessionID: 's', resume: false }]); await b.stop();
});
test('irrelevant inbox verification cannot undo later genuine progress invalidation', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  let release, enter; const entered = new Promise(r => { enter = r; });
  h.ctx.session.context = () => { enter(); return new Promise(r => { release = r; }); };
  const inbox = b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' })); await entered;
  const tick = b.tick();
  const progress = b.handleEvent(h.event('session.text.delta'));
  release([{ id: 'u', type: 'user' }]); await inbox; await tick; await progress;
  assert.equal(h.interrupts.length, 0); assert(h.calls.some(c => c.path === '/bridge/stall-cancel'));
  h.advance(30 * MINUTE); await b.tick(); assert.equal(h.creates().length, 2); await b.stop();
});
test('genuine new inbox arriving during stop lookup blocks the old stop before verification', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  h.ctx.session.list = async () => ({ data: [], cursor: {} });
  let release, enter; const entered = new Promise(r => { enter = r; });
  h.ctx.session.get = () => { enter(); return new Promise(r => { release = r; }); };
  const tick = b.tick(); await entered;
  const inbox = b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'v' }));
  h.ctx.session.get = async () => h.session; release(h.session); await tick; await inbox;
  await b.tick(); // Verification queues cancellation; the next poll delivers it.
  assert.equal(h.interrupts.length, 0); assert(h.calls.some(c => c.path === '/bridge/stall-cancel'));
  h.advance(30 * MINUTE); await b.tick(); assert.equal(h.creates().length, 2); await b.stop();
});
for (const type of ['session.text.delta', 'session.execution.succeeded', 'shutdown']) test(`ambiguous create is recovered with original id and cancelled after ${type}`, async () => {
  const h = fixture(); h.failCreate(true); const b = await stalled(h);
  const original = h.creates()[0].body;
  h.failCreate(false);
  if (type === 'shutdown') await b.stop();
  else { await b.handleEvent(h.event(type)); await b.tick(); }
  assert.equal(h.creates().length, 2); assert.deepEqual(h.creates()[1].body, original);
  assert(h.calls.some(c => c.path === '/bridge/stall-cancel' && c.body.id === 'opaque-0'));
  h.decide('stop'); await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
});
for (const type of ['session.text.delta', 'session.execution.succeeded', 'shutdown']) test(`late create success after ${type} cancels the returned opaque id`, async () => {
  const h = fixture(); const originalHTTP = h.input.http;
  let release, enter; const entered = new Promise(r => { enter = r; });
  h.input.http = async (path, init) => {
    const response = await originalHTTP(path, init);
    if (path !== '/bridge/stalls') return response;
    enter(); return new Promise(r => { release = () => r(response); });
  };
  const b = await createBridge(h.input); await b.start();
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' }));
  h.advance(30 * MINUTE); const tick = b.tick(); await entered;
  const invalidation = type === 'shutdown' ? b.stop() : b.handleEvent(h.event(type));
  release(); await tick; await invalidation;
  assert(h.calls.some(c => c.path === '/bridge/stall-cancel' && c.body.id === 'opaque-0'));
  assert.equal(h.creates().length, 1);
  h.decide('stop'); await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
});
test('unrecoverable creation uses bounded retries without new request ids or stale stop', async () => {
  const h = fixture(); h.failCreate(true); const b = await stalled(h);
  await b.handleEvent(h.event('session.text.delta'));
  await b.tick(); h.advance(5000); await b.tick(); h.advance(10_000); await b.tick();
  const attempts = h.creates().length; assert.equal(attempts, 3, 'one initial attempt plus two recovery attempts');
  await b.tick(); assert.equal(h.creates().length, attempts);
  assert.equal(new Set(h.creates().map(c => c.body.request_id)).size, 1);
  h.decide('stop'); await b.tick(); assert.equal(h.interrupts.length, 0); await b.stop();
  assert.equal(h.creates().length, attempts, 'shutdown must not restart exhausted recovery');
});
test('an unconfirmed creation cannot accept a decision with a missing opaque id', async () => {
  const h = fixture(); h.failCreate(true); const b = await stalled(h);
  h.decide('stop', { id: undefined }); await b.tick();
  assert.equal(h.interrupts.length, 0); await b.stop();
});
test('a replay of an older user inbox does not replace the current run', async () => {
  const h = fixture(); const b = await stalled(h);
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'v' }));
  h.advance(30 * MINUTE); await b.tick();
  const cancellations = h.calls.filter(c => c.path === '/bridge/stall-cancel').length;
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' }));
  h.decide('stop'); await b.tick();
  assert.deepEqual(h.interrupts, [{ sessionID: 's', resume: false }]);
  assert.equal(h.calls.filter(c => c.path === '/bridge/stall-cancel').length, cancellations + 1);
  await b.stop();
});
for (const context of [null, []]) test(`unverifiable inbox context ${JSON.stringify(context)} fails closed`, async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop');
  h.ctx.session.context = async () => context;
  await b.handleEvent(h.event('session.inbox.delivered', { inboxID: 'unknown' }));
  await b.tick(); assert.equal(h.interrupts.length, 0);
  await b.handleEvent(h.event('session.text.delta'));
  h.advance(30 * MINUTE); await b.tick(); assert.equal(h.creates().length, 2);
  await b.stop();
});
test('a permission event can seed a monitored run without a prior inbox', async () => {
  const h = fixture(); const b = await createBridge(h.input); await b.start();
  const p = { id: 'p', sessionID: 's', action: 'shell', resources: ['safe'] }; h.pending.push(p);
  await b.handleEvent(h.event('permission.asked', p));
  h.advance(30 * MINUTE); await b.tick(); assert.equal(h.creates().length, 1);
  await b.stop();
});
function subscription(h) {
  const deliveries = []; let wake;
  h.ctx.event = { subscribe: async function* ({ signal }) {
    const abort = () => wake?.(); signal.addEventListener('abort', abort, { once: true });
    try {
      while (!signal.aborted) {
        if (!deliveries.length) await new Promise(resolve => { wake = resolve; });
        if (signal.aborted) break;
        const delivery = deliveries.shift();
        if (!delivery) continue;
        yield delivery.event;
        delivery.consumed(); // Reader requested its next item, not handler completion.
      }
    } finally { signal.removeEventListener('abort', abort); }
  } };
  h.input.options.autoSchedule = true;
  return event => new Promise(consumed => { deliveries.push({ event, consumed }); wake?.(); });
}
for (const type of ['session.text.delta', 'session.inbox.delivered']) test(`production subscription reads ${type} behind unrelated queued work before a blocked stop`, { timeout: 4000 }, async t => {
  const h = fixture(), send = subscription(h); const b = await stalled(h);
  let release;
  t.after(async () => { release?.(h.session); await b.stop(); });
  h.decide('stop'); h.ctx.session.list = async () => ({ data: [], cursor: {} });
  let enter; const entered = new Promise(resolve => { enter = resolve; });
  h.ctx.session.get = () => { enter(); return new Promise(resolve => { release = resolve; }); };
  const tick = b.tick(); await entered;
  await send(h.event('permission.replied', { sessionID: 'unrelated', requestID: 'other' }));
  await send(h.event(type, type === 'session.inbox.delivered' ? { inboxID: 'v' } : {}));
  // Both were actually read by the production async subscription while tick is blocked.
  h.ctx.session.get = async () => h.session; release(h.session); await tick;
  await b.tick(); assert.equal(h.interrupts.length, 0);
  h.advance(30 * MINUTE); await b.tick(); assert.equal(h.creates().length, 2);
});
test('subscription overload bounds queued handlers and globally rejects stale decisions until reload', { timeout: 4000 }, async t => {
  const h = fixture(), send = subscription(h); const b = await stalled(h);
  let release; t.after(async () => { release?.(h.session); await b.stop(); });
  h.decide('stop'); h.ctx.session.list = async () => ({ data: [], cursor: {} });
  let enter; const entered = new Promise(resolve => { enter = resolve; });
  h.ctx.session.get = () => { enter(); return new Promise(resolve => { release = resolve; }); };
  const tick = b.tick(); await entered;
  for (let i = 0; i < 300; i++) await send(h.event('permission.replied', { sessionID: 'other', requestID: 'p' }));
  await send(h.event('session.text.delta'));
  h.ctx.session.get = async () => h.session; release(h.session); await tick; await b.tick();
  assert.equal(h.interrupts.length, 0);
  const count = h.calls.length; await b.tick(); assert.equal(h.calls.length, count, 'overload requires reload, not unsafe recovery');
});
test('new epoch cannot consume previous epoch stall decision', async () => {
  const h = fixture(); const b = await stalled(h); h.decide('stop'); await b.stop();
  const b2 = await createBridge({ ...h.input, instanceID: 'new-epoch' }); await b2.start();
  await b2.handleEvent(h.event('session.inbox.delivered', { inboxID: 'u' })); h.advance(30 * MINUTE); await b2.tick();
  assert.equal(h.interrupts.length, 0); assert.notEqual(h.creates()[0].body.request_id, h.creates()[1].body.request_id);
  await b2.stop();
});
