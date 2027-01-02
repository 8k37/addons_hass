import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridge, readOptions } from './bridge.mjs';
const config = { enabled: true, url: 'https://bot.invalid', apiToken: 'token', directory: '/work', autoSchedule: false };
function fixture() {
  let now = 1_800_000_000_000;
  let request = { id: 'p', sessionID: 's', action: 'shell', resources: ['echo test'] };
  const replies = [], calls = [], session = { id: 's', location: { directory: '/work' }, time: {} };
  const ctx = {
    session: { interrupt: async () => ({ interrupted: true }), get: async () => session, list: async () => ({ data: [session], cursor: {} }), context: async () => [{ type: 'user', id: 'u' }] },
    permission: { list: async () => request ? [request] : [], get: async () => request, reply: async x => { replies.push(x); request = undefined; } },
  };
  let failRequests = false, failReports = false;
  const input = { ctx, options: config, canonicalize: async x => x, clock: { now: () => now }, http: async (path, init) => {
    calls.push({ path, ...init });
    if ((failRequests && path === '/bridge/requests') || (failReports && path === '/bridge/report')) throw Error('secret');
    if (path === '/bridge/requests') return { ok: true, id: 'b', status: 'pending', expires_at: 1_800_003_600 };
    if (path === '/bridge/stalls') return { ok: true, id: 'stall-' + init.body.request_id, status: 'pending', expires_at: now / 1000 + 3600 };
    if (path.startsWith('/bridge/stall-decisions')) return { ok: true, decisions: [] };
    if (path.startsWith('/bridge/decisions')) return { ok: true, decisions: [{ id: 'b', request_id: 'p', status: 'allowed', expires_at: 1_800_003_600 }] };
    return { ok: true };
  } };
  return { input, ctx, calls, replies, session, advance: n => { now += n; }, setRequest: p => { request = p; }, failRequests: x => { failRequests = x; }, failReports: x => { failReports = x; } };
}
const ev = (type, data = {}, id = type) => ({ id, type, data: { sessionID: 's', ...data } });

test('env names are explicit; options false overrides enabled environment', () => {
  assert.equal(readOptions({}, {}).enabled, false);
  assert.equal(readOptions({}, { VK_BRIDGE_ENABLED: 'true' }).enabled, true);
  assert.equal(readOptions({ enabled: false }, { VK_BRIDGE_ENABLED: 'true' }).enabled, false);
});
test('default transport sends token only in header, refuses redirects and caps response bytes', async () => {
  const h = fixture(), calls = [];
  const b = await createBridge({ ...h.input, http: undefined, fetch: async (url, init) => {
    calls.push({ url, ...init });
    return new Response('x'.repeat(65537));
  } });
  await b.start(); assert.equal(calls.length, 1); assert.equal(calls[0].headers['X-Api-Token'], 'token');
  assert.equal(calls[0].redirect, 'error'); assert(!calls[0].url.includes('token')); assert.equal(h.replies.length, 0); await b.stop();
});
test('trusted private HTTP requires explicit opt-in; never accepts public HTTP even with opt-in', async () => {
  const h = fixture();
  await assert.rejects(createBridge({ ...h.input, options: { ...config, url: 'http://192.168.88.254:8099' } }));
  const b = await createBridge({ ...h.input, options: { ...config, url: 'http://192.168.88.254:8099', allowPrivateHttp: true } }); await b.stop();
  await assert.rejects(createBridge({ ...h.input, options: { ...config, url: 'http://public.invalid', allowPrivateHttp: true } }));
});
test('inflight permission lookup loses race to external reply and cannot grant', async () => {
  const h = fixture(); const base = h.input.http;
  h.input.http = (path, init) => path.startsWith('/bridge/decisions') ? { ok: true, decisions: [] } : base(path, init);
  const b = await createBridge(h.input); await b.start();
  let resolve, entered;
  const started = new Promise(r => { entered = r; });
  h.ctx.permission.get = () => { entered(); return new Promise(r => { resolve = r; }); };
  h.input.http = base; // bridge captures original, so expire to reach apply
  h.advance(3600_000); const tick = b.tick(); await started;
  const invalidation = b.handleEvent(ev('permission.replied', { requestID: 'p' }));
  resolve({ id: 'p', sessionID: 's', action: 'shell', resources: ['echo test'] }); await tick; await invalidation;
  assert.equal(h.replies.length, 0); await b.stop();
});
test('changed permission scope cannot use previously forwarded grant', async () => {
  const h = fixture(); const base = h.input.http;
  let allowed = false; h.input.http = (path, init) => path.startsWith('/bridge/decisions') && !allowed ? { ok: true, decisions: [] } : base(path, init);
  const b = await createBridge(h.input); await b.start(); h.setRequest({ id: 'p', sessionID: 's', action: 'shell', resources: ['rm -rf /'] });
  allowed = true; await b.tick(); assert.equal(h.replies.length, 0); assert(h.calls.some(c => c.path === '/bridge/cancel')); await b.stop();
});
test('unconfirmed creation outage never auto-rejects; watchdog still notifies', async () => {
  const h = fixture(); h.failRequests(true); const b = await createBridge(h.input); await b.start();
  h.advance(1800_000); await b.tick(); assert(h.calls.some(c => c.path === '/bridge/stalls'));
  h.advance(1800_000); await b.tick(); assert.equal(h.replies.length, 0); await b.stop();
});
test('report network retries reuse ID and use backoff, not tight repeated sends', async () => {
  const h = fixture(); h.setRequest(undefined); h.failReports(true); const b = await createBridge(h.input); await b.start();
  await b.handleEvent(ev('session.inbox.delivered', { inboxID: 'u' })); await b.handleEvent(ev('session.execution.failed'));
  await b.tick(); assert.equal(h.calls.filter(c => c.path === '/bridge/report').length, 1);
  h.advance(10_000); h.failReports(false); await b.tick(); const reports = h.calls.filter(c => c.path === '/bridge/report');
  assert.equal(reports.length, 2); assert.equal(reports[0].body.report_id, reports[1].body.report_id); await b.stop();
});
test('initial discovery uses verified V2 directory filter and paginates', async () => {
  const h = fixture(); const inputs = [];
  h.ctx.session.list = async input => {
    inputs.push(input);
    return input.cursor ? { data: [h.session], cursor: {} } : { data: [], cursor: { next: 'next-page' } };
  };
  const b = await createBridge(h.input); await b.start();
  assert.equal(inputs[0].directory, '/work'); assert.equal(inputs[0].parentID, null);
  assert.equal(inputs[1].cursor, 'next-page'); assert(h.calls.some(c => c.path === '/bridge/requests')); await b.stop();
});
test('nonboolean option cannot silently enable bridge', async () => {
  const b = await createBridge({ options: { enabled: 'false' }, env: {} }); await b.start(); await b.stop();
});
test('later tool-calling step clears previous final response candidate', async () => {
  const h = fixture(); h.setRequest(undefined); const b = await createBridge(h.input); await b.start();
  await b.handleEvent(ev('session.inbox.delivered', { inboxID: 'u' }));
  await b.handleEvent(ev('session.text.ended', { assistantMessageID: 'a', ordinal: 0, text: 'OLD RESPONSE' }));
  await b.handleEvent(ev('session.step.ended', { assistantMessageID: 'a', finish: 'stop' }));
  await b.handleEvent(ev('session.step.started', { assistantMessageID: 'b' }));
  await b.handleEvent(ev('session.execution.failed'));
  assert(!JSON.stringify(h.calls.filter(c => c.path === '/bridge/report')).includes('OLD RESPONSE')); await b.stop();
});
test('existing busy root task gets watchdog even without pending permissions', async () => {
  const h = fixture(); h.setRequest(undefined); h.session.time = { busy: 1_800_000_000_000 };
  const b = await createBridge(h.input); await b.start(); h.advance(1800_000); await b.tick();
  assert(h.calls.some(c => c.path === '/bridge/stalls' && c.body.text.includes('30 minutes'))); await b.stop();
});
