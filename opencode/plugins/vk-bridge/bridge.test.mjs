import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridge } from './bridge.mjs';

function harness(overrides = {}) {
  let time = 1_800_000_000_000;
  const calls = [], replies = [];
  const sessions = new Map([['s', { id: 's', title: 'Task', location: { directory: '/work' } }]]);
  const pending = new Map([['p', { id: 'p', sessionID: 's', action: 'shell', resources: ['echo hello'] }]]);
  let decisions = [], fail = false;
  const ctx = {
    session: {
      interrupt: async () => ({ interrupted: true }),
      list: async () => ({ data: [...sessions.values()], cursor: {} }),
      get: async ({ sessionID }) => sessions.get(sessionID),
      context: async () => ['u1', 'u2'].map(id => ({ id, type: 'user' })), 
    },
    permission: {
      list: async ({ sessionID }) => [...pending.values()].filter(p => p.sessionID === sessionID),
      get: async ({ requestID }) => pending.get(requestID),
      reply: async input => { replies.push(input); pending.delete(input.requestID); },
    },
  };
  const http = async (path, init) => {
    calls.push({ path, ...init });
    if (fail) throw Error('secret exception');
    if (path === '/bridge/requests') return { ok: true, id: 'binding-' + init.body.request_id, status: 'pending', expires_at: time / 1000 + 3600 };
    if (path.startsWith('/bridge/decisions')) return { ok: true, decisions };
    if (path === '/bridge/stalls') return { ok: true, id: 'stall-' + init.body.request_id, status: 'pending', expires_at: time / 1000 + 3600 };
    if (path.startsWith('/bridge/stall-decisions')) return { ok: true, decisions: [] };
    return { ok: true };
  };
  const config = { ctx, http, options: { enabled: true, url: 'https://bot.invalid', apiToken: 'test-token', directory: '/work', autoSchedule: false }, clock: { now: () => time }, canonicalize: async p => p === '/alias' ? '/work' : p, instanceID: 'epoch-1', ...overrides };
  return { config, calls, replies, pending, sessions, ctx, setTime: t => { time = t; }, advance: n => { time += n; }, setFail: b => { fail = b; }, allow: (status = 'allowed', extra = {}) => { decisions = [{ id: 'binding-p', request_id: 'p', status, expires_at: 1_800_003_600, ...extra }]; }, reports: () => calls.filter(c => c.path === '/bridge/report') };
}
const event = (type, data = {}, id = Math.random().toString()) => ({ id, type, created: 1_800_000_000_000, data: { sessionID: 's', ...data } });
async function run(h, b, id = 'u1') { await b.handleEvent(event('session.inbox.delivered', { inboxID: id }, id)); }

test('disabled by default: no API capability or traffic needed', async () => {
  const b = await createBridge({ options: {}, env: {} }); await b.start(); await b.tick(); await b.stop();
});
test('stable canonical client and fresh epoch registration before requests', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start();
  assert.equal(h.calls[0].path, '/bridge/register');
  assert.equal(h.calls[1].path, '/bridge/requests');
  const other = await createBridge({ ...h.config, options: { ...h.config.options, directory: '/alias' }, instanceID: 'epoch-2' });
  assert.equal(b.clientID, other.clientID); await b.stop();
});
test('only matching current live request can receive once, once only', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); h.allow(); await b.tick(); await b.tick();
  assert.deepEqual(h.replies, [{ sessionID: 's', requestID: 'p', decision: 'once' }]); await b.stop();
});
test('expiry overrides a previously allowed decision', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); h.allow(); h.advance(3600_000); await b.tick();
  assert.equal(h.replies[0].decision, 'reject'); await b.stop();
});
test('deadline is rechecked after slow live-state lookup immediately before reply', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); h.allow();
  h.ctx.permission.get = async () => { h.advance(3600_000); return h.pending.get('p'); };
  await b.tick(); assert.equal(h.replies[0].decision, 'reject'); await b.stop();
});
test('external reply cancels buttons; unknown and mismatched bot IDs cannot authorize', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); h.allow('allowed', { id: 'forged' }); await b.tick();
  assert.equal(h.replies.length, 0); h.pending.clear(); await b.tick();
  assert(h.calls.some(c => c.path === '/bridge/cancel')); assert.equal(h.replies.length, 0); await b.stop();
});
test('external permission event invalidates even while get still returns stale request', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start();
  await b.handleEvent(event('permission.replied', { requestID: 'p' })); h.allow(); await b.tick();
  assert.equal(h.replies.length, 0); await b.stop();
});
test('foreign folders, prefix folders, children and moved sessions stay in UI', async () => {
  const h = harness(); h.sessions.get('s').parentID = 'parent'; const b = await createBridge(h.config); await b.start();
  assert.equal(h.calls.filter(c => c.path === '/bridge/requests').length, 0);
  delete h.sessions.get('s').parentID; h.sessions.get('s').location.directory = '/work-other'; await b.tick();
  assert.equal(h.calls.filter(c => c.path === '/bridge/requests').length, 0); await b.stop();
});
test('large unsupported permission produces UI notice, no keyboard and no expiry reject', async () => {
  const h = harness(); h.pending.get('p').resources = ['x'.repeat(3100)]; const b = await createBridge(h.config); await b.start();
  assert.equal(h.calls.filter(c => c.path === '/bridge/requests').length, 0); assert.match(h.reports()[0].body.text, /OpenCode UI/);
  h.advance(7200_000); await b.tick(); assert.equal(h.replies.length, 0); await b.stop();
});
test('network registration retries are idempotent and fail closed', async () => {
  const h = harness(); h.setFail(true); const b = await createBridge(h.config); await b.start(); assert.equal(h.replies.length, 0);
  h.setFail(false); await b.tick(); const registrations = h.calls.filter(c => c.path === '/bridge/register');
  assert.deepEqual(registrations[0].body, registrations[1].body); h.allow(); await b.tick(); assert.equal(h.replies.length, 1); await b.stop();
});
test('malformed request or decision responses never approve', async () => {
  for (const result of [{ ok: true, decisions: null }, { ok: true, decisions: [{ id: 'binding-p', request_id: 'p', status: 'allowed', expires_at: 'bad' }] }, { ok: false }]) {
    const h = harness(); const http = h.config.http; h.config.http = (path, init) => path.startsWith('/bridge/decisions') ? result : http(path, init);
    const b = await createBridge(h.config); await b.start(); await b.tick(); assert.equal(h.replies.length, 0); await b.stop();
  }
});
test('reports only final public assistant text, per user run, reconnect replay deduplicated', async () => {
  const h = harness(); h.pending.clear(); const b = await createBridge(h.config); await b.start();
  await b.handleEvent(event('session.idle')); assert.equal(h.reports().length, 0); await run(h, b);
  await b.handleEvent(event('session.step.started', { assistantMessageID: 'a' }));
  await b.handleEvent(event('session.reasoning.ended', { text: 'PRIVATE' }));
  await b.handleEvent(event('session.tool.success', { content: [{ type: 'text', text: 'TOOL SECRET' }] }));
  await b.handleEvent(event('session.text.ended', { assistantMessageID: 'a', ordinal: 0, text: 'Public final' }));
  await b.handleEvent(event('session.step.ended', { assistantMessageID: 'a', finish: 'stop' }));
  const done = event('session.execution.succeeded', {}, 'done'); await b.handleEvent(done); await b.handleEvent(done); await run(h, b); await b.handleEvent(done);
  assert.equal(h.reports().length, 1); assert.match(h.reports()[0].body.text, /Public final/); assert.doesNotMatch(JSON.stringify(h.reports()), /PRIVATE|TOOL SECRET/);
  await run(h, b, 'u2'); await b.handleEvent(event('session.execution.failed', { error: { message: 'PRIVATE ERROR' } }));
  assert.equal(h.reports().length, 2); assert.doesNotMatch(JSON.stringify(h.reports()), /PRIVATE ERROR/); await b.stop();
});
test('watchdog sends one control after 30 minutes; polling is not progress', async () => {
  const h = harness(); h.pending.clear(); const b = await createBridge(h.config); await b.start(); await run(h, b);
  const stalls = () => h.calls.filter(c => c.path === '/bridge/stalls');
  h.advance(1799_999); await b.tick(); assert.equal(stalls().length, 0);
  h.advance(1); await b.tick(); assert.equal(stalls().length, 1); assert.match(stalls()[0].body.text, /30 minutes/);
  h.advance(1800_000); await b.tick(); assert.equal(stalls().length, 1);
  await b.handleEvent(event('session.text.delta', { delta: 'progress' })); h.advance(1800_000); await b.tick(); assert.equal(stalls().length, 2);
  await b.handleEvent(event('session.execution.succeeded')); h.advance(1800_000); await b.tick();
  assert.equal(stalls().length, 2); assert.equal(h.reports().length, 1); await b.stop();
});
test('existing pending permissions trigger watchdog and permission polling does not reset it', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); h.advance(1800_000); await b.tick(); await b.tick();
  const stalls = h.calls.filter(c => c.path === '/bridge/stalls');
  assert.equal(stalls.length, 1); assert.match(stalls[0].body.text, /30 minutes/); await b.stop();
});
test('restart ignores old decisions and stop prevents further work', async () => {
  const h = harness(); const b = await createBridge(h.config); await b.start(); await b.stop(); h.allow(); await b.tick(); assert.equal(h.replies.length, 0);
  const http = h.config.http; const b2 = await createBridge({ ...h.config, instanceID: 'epoch-2', http: async (path, init) => path === '/bridge/requests' ? { ok: true, id: 'new-binding', status: 'pending', expires_at: 1_800_003_600 } : http(path, init) });
  await b2.start(); await b2.tick(); assert.equal(h.replies.length, 0); await b2.stop();
});
test('configuration rejects insecure remote URL, blank token and missing V2 APIs', async () => {
  for (const options of [{ url: 'http://public.example' }, { apiToken: '' }]) {
    const h = harness(); await assert.rejects(createBridge({ ...h.config, options: { ...h.config.options, ...options } }));
  }
  const h = harness(); await assert.rejects(createBridge({ ...h.config, ctx: {} }), /V2/);
});
