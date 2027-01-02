import test from 'node:test';
import assert from 'node:assert/strict';
import { createBridge } from './bridge.mjs';

const MINUTE = 60_000;
const CHANNELS = ['/bridge/decisions', '/bridge/stall-decisions'];

function fixture(count = 0) {
  let now = 1_800_000_000_000, eventID = 0;
  const calls = [], replies = [], interrupts = [], sessions = new Map(), pending = new Map();
  const permissions = new Map(), stalls = new Map();
  // Without ids filtering either endpoint really returns a body above the transport's 64 KiB limit.
  const history = new Map(CHANNELS.map(path => [path, Array.from({ length: 600 }, (_, i) => ({
    id: `retained-${path}-${i}`, request_id: `old-request-${i}`, status: 'cancelled',
    expires_at: 1_799_999_999, text: 'retained history '.repeat(12),
  }))]));
  function addSession(id) {
    sessions.set(id, { id, title: id, location: { directory: '/work' } });
  }
  function addPermission(id, sessionID) {
    const p = { id, sessionID, action: 'shell', resources: ['echo safe'] };
    pending.set(id, p);
    return p;
  }
  for (let i = 0; i < count; i++) {
    addSession(`s-${i}`);
    addPermission(`request-${i}`, `s-${i}`);
  }
  const ctx = {
    session: {
      list: async () => ({ data: [...sessions.values()], cursor: {} }),
      get: async ({ sessionID }) => sessions.get(sessionID),
      context: async () => [{ id: 'user-inbox', type: 'user' }],
      interrupt: async input => { interrupts.push(input); return { interrupted: true }; },
    },
    permission: {
      list: async ({ sessionID }) => [...pending.values()].filter(p => p.sessionID === sessionID),
      get: async ({ requestID }) => pending.get(requestID),
      reply: async input => { replies.push(input); pending.delete(input.requestID); },
    },
  };
  const fetch = async (input, init) => {
    const url = new URL(input), body = init.body ? JSON.parse(init.body) : undefined;
    const call = { path: url.pathname, method: init.method, params: url.searchParams, body };
    calls.push(call);
    let result = { ok: true };
    if (url.pathname === '/bridge/requests' || url.pathname === '/bridge/stalls') {
      const records = url.pathname === '/bridge/requests' ? permissions : stalls;
      if (!records.has(body.request_id)) records.set(body.request_id, {
        // These IDs are deliberately opaque and require URL encoding; they are not request IDs.
        id: `${records === permissions ? 'permission' : 'stall'} opaque /+?&=${records.size}`,
        request_id: body.request_id, status: 'pending', expires_at: now / 1000 + 3600,
      });
      result = { ok: true, ...records.get(body.request_id) };
    } else if (CHANNELS.includes(url.pathname)) {
      const records = url.pathname === '/bridge/decisions' ? permissions : stalls;
      const all = [...history.get(url.pathname), ...records.values()];
      const ids = url.searchParams.get('ids');
      result = { ok: true, decisions: ids === null ? all : all.filter(d => ids.split(',').includes(d.id)) };
    }
    const json = JSON.stringify(result);
    call.responseBytes = Buffer.byteLength(json);
    return new Response(json, { status: 200, headers: { 'Content-Type': 'application/json' } });
  };
  const input = {
    ctx, fetch, env: {}, instanceID: 'history-epoch', canonicalize: async path => path,
    clock: { now: () => now },
    options: { enabled: true, url: 'https://bot.invalid', apiToken: 'test-token', directory: '/work', autoSchedule: false },
  };
  return {
    input, calls, replies, interrupts, pending, permissions, stalls, history,
    addSession, addPermission, advance: ms => { now += ms; },
    event: (type, sessionID, data = {}) => ({ id: `event-${++eventID}`, type, data: { sessionID, ...data } }),
  };
}

function idsOf(records) { return new Set([...records.values()].map(record => record.id)); }

function assertFiltered(calls, path, allowed, { cover = false } = {}) {
  const polls = calls.filter(call => call.path === path);
  const observed = [];
  for (const call of polls) {
    assert.equal(call.method, 'GET');
    assert.equal(call.params.getAll('ids').length, 1, `${path} must never request unfiltered history`);
    assert(call.params.get('client_id'), 'client identity is retained');
    assert.equal(call.params.get('instance_id'), 'history-epoch');
    const raw = call.params.get('ids');
    const ids = raw === '' ? [] : raw.split(',');
    assert(ids.length <= 50, `${path} must chunk opaque IDs at 50`);
    assert.equal(new Set(ids).size, ids.length, 'IDs within a chunk are unique');
    for (const id of ids) assert(allowed.has(id), `${path} requested an inactive or unknown ID: ${id}`);
    assert(call.responseBytes <= 65536, 'filtered history must fit the real fetch transport limit');
    observed.push(...ids);
  }
  if (cover) {
    assert.deepEqual(new Set(observed), allowed, `${path} must cover every active binding`);
    if (allowed.size > 50) assert(polls.length >= 2, `${path} needs multiple chunks`);
  }
}

function assertBoth(calls, permissionIDs, stallIDs, options) {
  assertFiltered(calls, CHANNELS[0], permissionIDs, options);
  assertFiltered(calls, CHANNELS[1], stallIDs, options);
}

test('both decision channels chunk more than 50 active opaque IDs despite oversized retained history', async () => {
  const h = fixture(57);
  for (const rows of h.history.values()) {
    assert(Buffer.byteLength(JSON.stringify({ ok: true, decisions: rows })) > 65536);
  }
  const b = await createBridge(h.input);
  try {
    await b.start();
    assert.equal(h.permissions.size, 57);
    assertBoth(h.calls, idsOf(h.permissions), new Set(), { cover: true });

    h.advance(30 * MINUTE);
    let from = h.calls.length;
    await b.tick();
    assert.equal(h.stalls.size, 57, 'each monitored session has a separate stall binding');
    assertBoth(h.calls.slice(from), idsOf(h.permissions), idsOf(h.stalls));

    from = h.calls.length;
    await b.tick();
    assertBoth(h.calls.slice(from), idsOf(h.permissions), idsOf(h.stalls), { cover: true });

    // Select late-created bindings so a first-chunk-only implementation cannot pass.
    const permission = [...h.permissions.values()].at(-1);
    const stall = [...h.stalls.values()].at(-1);
    permission.status = 'allowed';
    stall.status = 'stop';
    from = h.calls.length;
    await b.tick();
    assertBoth(h.calls.slice(from), idsOf(h.permissions), idsOf(h.stalls), { cover: true });
    assert.deepEqual(h.replies, [{ sessionID: 's-56', requestID: 'request-56', decision: 'once' }]);
    assert.deepEqual(h.interrupts, [{ sessionID: 's-56', resume: false }]);

    const remainingPermissions = idsOf(h.permissions), remainingStalls = idsOf(h.stalls);
    remainingPermissions.delete(permission.id);
    remainingStalls.delete(stall.id);
    from = h.calls.length;
    await b.tick();
    assertBoth(h.calls.slice(from), remainingPermissions, remainingStalls, { cover: true });
    assert.equal(h.replies.length, 1, 'retained allowed decisions cannot replay a grant');
    assert.equal(h.interrupts.length, 1, 'retained stop decisions cannot replay an interrupt');

    // External resolution/progress must also remove bindings from the next poll, not just ignore responses.
    const externallyReplied = h.permissions.get('request-0');
    h.pending.delete('request-0');
    await b.handleEvent(h.event('permission.replied', 's-0', { requestID: 'request-0' }));
    await b.handleEvent(h.event('session.text.delta', 's-1', { delta: 'progress' }));
    remainingPermissions.delete(externallyReplied.id);
    remainingStalls.delete([...h.stalls.values()][1].id);
    from = h.calls.length;
    await b.tick();
    assertBoth(h.calls.slice(from), remainingPermissions, remainingStalls, { cover: true });
  } finally { await b.stop(); }
});

test('empty decision sets skip HTTP or explicitly send ids empty, never retained history', async () => {
  const h = fixture();
  const b = await createBridge(h.input);
  try {
    await b.start();
    await b.tick();
    assertBoth(h.calls, new Set(), new Set());
    assert.equal(h.replies.length, 0);
    assert.equal(h.interrupts.length, 0);
  } finally { await b.stop(); }
});

test('permission.asked still forwards immediately through fetch without waiting for a scheduled tick', async () => {
  const h = fixture();
  h.addSession('event-session');
  const b = await createBridge(h.input);
  try {
    await b.start();
    const p = h.addPermission('event-request', 'event-session');
    const from = h.calls.length;
    await b.handleEvent(h.event('permission.asked', 'event-session', p));
    const calls = h.calls.slice(from);
    const creates = calls.filter(call => call.path === '/bridge/requests');
    assert.equal(creates.length, 1, 'event handling itself forwards the new permission');
    assert.equal(creates[0].method, 'POST');
    assert.equal(creates[0].body.request_id, p.id);
    assertBoth(calls, idsOf(h.permissions), new Set());
    assert.equal(h.replies.length, 0, 'creation alone is not approval');
  } finally { await b.stop(); }
});
