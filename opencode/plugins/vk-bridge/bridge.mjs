import { createHash, randomUUID } from 'node:crypto';
import { realpath } from 'node:fs/promises';
import { isAbsolute } from 'node:path';

const HOUR = 3_600_000;
const STALL = 1_800_000;
const hash = value => createHash('sha256').update(value).digest('hex');
const validString = value => typeof value === 'string' && value.length > 0;
const statuses = new Set(['pending', 'allowed', 'denied', 'expired', 'cancelled']);
const stallStatuses = new Set(['pending', 'wait', 'stop', 'expired', 'cancelled']);
// Deliberately exclude reasoning, context, raw tool output and provider errors.
export const EVENT_TYPES = [
  'permission.asked', 'permission.replied', 'session.inbox.delivered',
  'session.step.started', 'session.step.first-token', 'session.step.streamed', 'session.step.ended',
  'session.text.delta', 'session.text.ended', 'session.tool.progress', 'session.tool.success', 'session.tool.failed',
  'session.execution.succeeded', 'session.execution.failed', 'session.execution.interrupted',
];

export function readOptions(options = {}, env = process.env) {
  return {
    enabled: options.enabled ?? env.VK_BRIDGE_ENABLED === 'true',
    url: options.url ?? env.VK_BRIDGE_URL,
    apiToken: options.apiToken ?? env.VK_BRIDGE_API_TOKEN,
    directory: options.directory ?? env.VK_BRIDGE_DIRECTORY,
    instance: options.instance ?? env.VK_BRIDGE_INSTANCE ?? 'default',
    allowPrivateHttp: options.allowPrivateHttp ?? env.VK_BRIDGE_ALLOW_PRIVATE_HTTP === 'true',
    autoSchedule: options.autoSchedule ?? true,
  };
}

function validateURL(value, allowPrivateHttp) {
  const url = new URL(value);
  const host = url.hostname;
  const loopback = host === 'localhost' || host === '127.0.0.1' || host === '[::1]';
  const privateIPv4 = /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(host);
  if (url.username || url.password || url.search || url.hash || !['http:', 'https:'].includes(url.protocol) ||
      (url.protocol === 'http:' && !loopback && !(allowPrivateHttp && privateIPv4))) {
    throw Error('VK bridge requires HTTPS or explicit trusted private-network HTTP');
  }
  return url.origin + url.pathname.replace(/\/$/, '');
}

export async function createBridge({ ctx, options, env, clock = { now: Date.now }, http,
  canonicalize = realpath, instanceID = randomUUID(), fetch: fetcher = globalThis.fetch } = {}) {
  const config = readOptions(options, env);
  if (config.enabled !== true) return { start: async () => {}, tick: async () => {}, handleEvent: async () => {}, stop: async () => {} };
  if (!validString(config.apiToken) || !config.apiToken.trim()) throw Error('VK bridge requires API token');
  if (!validString(config.directory) || !isAbsolute(config.directory)) throw Error('VK bridge requires absolute directory');
  const base = validateURL(config.url, config.allowPrivateHttp);
  for (const [domain, methods] of Object.entries({ session: ['get', 'list', 'interrupt'], permission: ['list', 'get', 'reply'] })) {
    if (methods.some(method => typeof ctx?.[domain]?.[method] !== 'function')) throw Error('VK bridge requires OpenCode V2 2.7.0 APIs');
  }
  if (typeof ctx.session.context !== 'function') throw Error('VK bridge requires OpenCode V2 context');
  const directory = await canonicalize(config.directory);
  const clientID = `vk-${hash(`${directory}\0${config.instance}`)}`;
  const identity = { client_id: clientID, instance_id: instanceID };
  const controller = new AbortController();
  let stopped = false, started = false, registered = false, eventOverflow = false, timer, streamTask, queue = Promise.resolve();
  const bindings = new Map(), finishedPermissions = new Set(), runs = new Map(), seen = new Set(), reports = new Map(), cancels = new Map();
  const retiredPermissions = new Set();
  const stallCancels = new Map(), retiredStalls = new Set(), activity = new Map();
  function sessionActivity(sessionID) {
    if (!activity.has(sessionID)) activity.set(sessionID, { sequence: 0, invalidation: 0, inbox: new Set(), userInboxes: new Set() });
    return activity.get(sessionID);
  }
  function serial(fn) { const result = queue.then(() => stopped ? undefined : fn()); queue = result.catch(() => {}); return result; }
  async function request(path, body, cleanup = false) {
    const signal = cleanup ? (cleanup === true ? AbortSignal.timeout(5000) : cleanup) : AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]);
    let result;
    if (http) result = await http(path, { method: body ? 'POST' : 'GET', body, signal, headers: { 'X-Api-Token': config.apiToken } });
    else {
      const response = await fetcher(base + path, { method: body ? 'POST' : 'GET', redirect: 'error', signal,
        headers: { 'X-Api-Token': config.apiToken, 'Content-Type': 'application/json' }, ...(body ? { body: JSON.stringify(body) } : {}) });
      if (!response.ok) throw Error('Bridge unavailable');
      const reader = response.body.getReader(); let size = 0; const chunks = [];
      try { while (true) { const { value, done } = await reader.read(); if (done) break; size += value.byteLength; if (size > 65536) throw Error('Bridge response too large'); chunks.push(value); } }
      finally { await reader.cancel().catch(() => {}); }
      result = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    }
    if (!result || result.ok !== true) throw Error('Invalid bridge response');
    return result;
  }
  async function inScope(sessionID) {
    const session = await ctx.session.get({ sessionID }, { signal: controller.signal });
    if (!session || session.parentID || !validString(session.location?.directory)) return;
    if (await canonicalize(session.location.directory) !== directory) return;
    return session;
  }
  const keyOf = p => `${p.sessionID}\0${p.id}`;
  function enqueueReport(id, text) {
    if (reports.has(id)) return;
    reports.set(id, { text: [...text].slice(0, 3500).join(''), sent: false, attempts: 0, next: 0 });
  }
  async function flushReports() {
    for (const [report_id, report] of reports) {
      if (report.sent || report.attempts >= 8 || stopped || clock.now() < report.next) continue;
      try {
        report.attempts++;
        report.next = clock.now() + Math.min(300_000, 5000 * 2 ** (report.attempts - 1));
        await request('/bridge/report', { ...identity, report_id, text: report.text }); report.sent = true;
      } catch { /* no sensitive logs */ }
    }
  }
  function cancel(binding) {
    binding.cancelled = true;
    if (binding.id) {
      retiredPermissions.delete(binding);
      if (!binding.cancelQueued) {
        binding.cancelQueued = true;
        cancels.set(binding.id, { attempts: 0, next: 0 });
      }
    } else if (binding.attempted && (binding.recoveryAttempts ?? 0) < 2 && clock.now() < binding.deadline) {
      retiredPermissions.add(binding);
    }
  }
  async function flushCancels(cleanup = false) {
    for (const [id, cancellation] of cancels) {
      if (cleanup?.aborted) break;
      if (cancellation.inFlight || (!cleanup && clock.now() < cancellation.next)) continue;
      cancellation.inFlight = true;
      cancellation.attempts++;
      cancellation.next = clock.now() + 5000 * 2 ** (cancellation.attempts - 1);
      try { await request('/bridge/cancel', { ...identity, id }, cleanup); cancels.delete(id); }
      catch { if (cancellation.attempts >= 3) cancels.delete(id); }
      finally { cancellation.inFlight = false; }
    }
  }
  async function createPermission(binding, cleanup = false) {
    binding.attempted = true;
    binding.inFlight = true;
    try {
      const response = await request('/bridge/requests', { ...identity, request_id: binding.request.id, text: binding.text }, cleanup);
      if (validString(response.id)) binding.id = response.id;
      if (!binding.id || !statuses.has(response.status) || !Number.isFinite(response.expires_at)) {
        cancel(binding); throw Error('Invalid request response');
      }
      binding.deadline = Math.min(binding.deadline, response.expires_at * 1000);
      if (response.status === 'cancelled') cancel(binding);
    } finally {
      binding.inFlight = false;
      if (binding.cancelled || stopped || eventOverflow || finishedPermissions.has(keyOf(binding.request)) || clock.now() >= binding.deadline) cancel(binding);
      // This also covers transports that return success only after shutdown's budget.
      if (stopped && binding.id && !cleanup) await flushCancels(AbortSignal.timeout(5000));
    }
  }
  async function recoverPermissions(cleanup = false) {
    for (const binding of retiredPermissions) {
      if (cleanup?.aborted) break;
      if (binding.inFlight) continue;
      if (binding.id || (binding.recoveryAttempts ?? 0) >= 2 || clock.now() >= binding.deadline) { retiredPermissions.delete(binding); continue; }
      if (!cleanup && clock.now() < (binding.recoveryNext ?? 0)) continue;
      binding.recoveryAttempts = (binding.recoveryAttempts ?? 0) + 1;
      binding.recoveryNext = clock.now() + 5000 * 2 ** (binding.recoveryAttempts - 1);
      try { await createPermission(binding, cleanup); } catch { /* recover only to cancel, never to authorize */ }
      if (binding.id || binding.recoveryAttempts >= 2) retiredPermissions.delete(binding);
    }
  }
  function cancelStallBinding(binding) {
    if (!binding) return;
    binding.cancelled = true;
    if (binding.id) {
      retiredStalls.delete(binding);
      if (!binding.cancelQueued) {
        binding.cancelQueued = true;
        stallCancels.set(binding.id, { attempts: 0, next: 0 });
      }
    } else if (binding.attempts > 0 && (binding.recoveryAttempts ?? 0) < 2 && clock.now() < binding.deadline) {
      retiredStalls.add(binding);
    }
  }
  function cancelStall(run) { cancelStallBinding(run?.stall); }
  async function flushStallCancels(cleanup = false) {
    for (const [id, cancellation] of stallCancels) {
      if (cleanup?.aborted) break;
      if (cancellation.inFlight || (!cleanup && clock.now() < cancellation.next)) continue;
      cancellation.inFlight = true;
      cancellation.attempts++;
      cancellation.next = clock.now() + 5000 * 2 ** (cancellation.attempts - 1);
      try { await request('/bridge/stall-cancel', { ...identity, id }, cleanup); stallCancels.delete(id); }
      catch { if (cancellation.attempts >= 3) stallCancels.delete(id); /* expiry/new epoch is the outage fallback */ }
      finally { cancellation.inFlight = false; }
    }
  }
  async function createStall(binding, cleanup = false) {
    binding.inFlight = true;
    try {
      const response = await request('/bridge/stalls', { ...identity, request_id: binding.requestID, text: binding.text }, cleanup);
      // Retain a valid opaque id even if the rest of the response is malformed, so it can be cancelled.
      if (validString(response.id)) binding.id = response.id;
      if (!binding.id || !stallStatuses.has(response.status) || !Number.isFinite(response.expires_at)) {
        cancelStallBinding(binding); throw Error('Invalid stall response');
      }
      binding.deadline = Math.min(binding.deadline, response.expires_at * 1000);
      if (response.status === 'expired' || response.status === 'cancelled') cancelStallBinding(binding);
    } finally {
      // A late success can arrive after cancellation, run replacement, or shutdown.
      binding.inFlight = false;
      if (binding.cancelled || stopped || clock.now() >= binding.deadline) cancelStallBinding(binding);
      // Even an abort-ignoring transport may return an id after stop's wait budget.
      // Attempt cancellation once with a bounded signal; never restart polling or recovery.
      if (stopped && binding.id && !cleanup) await flushStallCancels(AbortSignal.timeout(5000));
    }
  }
  async function recoverStalls(cleanup = false) {
    for (const binding of retiredStalls) {
      if (cleanup?.aborted) break;
      if (binding.inFlight) continue;
      if (binding.id || (binding.recoveryAttempts ?? 0) >= 2 || clock.now() >= binding.deadline) { retiredStalls.delete(binding); continue; }
      if (!cleanup && clock.now() < (binding.recoveryNext ?? 0)) continue;
      binding.recoveryAttempts = (binding.recoveryAttempts ?? 0) + 1;
      binding.recoveryNext = clock.now() + 5000 * 2 ** (binding.recoveryAttempts - 1);
      // Recovery uses exactly the original idempotency key and text, never a new reminder.
      try { await createStall(binding, cleanup); } catch { /* bounded recovery; no stop can use a cancelled binding */ }
      if (binding.id || binding.recoveryAttempts >= 2) retiredStalls.delete(binding);
    }
  }
  function liveStall(sessionID, run, binding, ignoreInbox = false) {
    const state = sessionActivity(sessionID);
    return !stopped && !eventOverflow && registered && runs.get(sessionID) === run && run.active && !run.invalidated &&
      (ignoreInbox || state.inbox.size === 0) && (run.generation ?? 0) >= state.invalidation &&
      run.stall === binding && !binding.cancelled && run.episode === binding.episode && clock.now() < binding.deadline;
  }
  async function readDecisions(path, ids) {
    const decisions = [], unique = [...new Set(ids.filter(validString))];
    // Empty/ambiguous bindings never trigger an unfiltered history query.
    for (let offset = 0; offset < unique.length && !stopped && !eventOverflow; offset += 50) {
      const batch = unique.slice(offset, offset + 50);
      try {
        const response = await request(`${path}?${new URLSearchParams({ ...identity, ids: batch.join(',') })}`);
        if (!Array.isArray(response.decisions) || response.decisions.length > 50) throw Error('Invalid decisions');
        decisions.push(...response.decisions.filter(d => batch.includes(d?.id)));
      } catch { /* isolate failed chunks; local expiry still runs */ }
    }
    return decisions;
  }
  async function pollStalls() {
    const decisions = await readDecisions('/bridge/stall-decisions', [...runs.entries()]
      .filter(([sessionID, run]) => run.stall && liveStall(sessionID, run, run.stall))
      .map(([, run]) => run.stall.id));
    for (const [sessionID, run] of runs) {
      try {
        const state = sessionActivity(sessionID);
        if (!run.active || run.invalidated || (run.generation ?? 0) < state.invalidation) { cancelStall(run); continue; }
        if (state.inbox.size > 0) continue; // Verification is a temporary gate, not an invalidation.
        if (!run.stalled && clock.now() >= (run.remindAt ?? run.last + STALL)) {
          if (!await inScope(sessionID) || run.invalidated || stopped || state.inbox.size > 0 || (run.generation ?? 0) < state.invalidation) continue;
          run.stalled = true;
          run.reminder = (run.reminder ?? 0) + 1;
          run.stall = { requestID: `stall-${hash(`${instanceID}\0${sessionID}\0${run.id}\0${run.episode}\0${run.reminder}`)}`,
            episode: run.episode, deadline: clock.now() + HOUR, cancelled: false, attempts: 0, next: 0,
            text: 'OpenCode: no progress or response for 30 minutes. This notification does not pause the active process. Continue waiting snoozes stall reminders for 1 hour; Stop task interrupts this task. Pending permissions remain separate. Controls expire in 1 hour.' };
        }
        const binding = run.stall;
        if (!binding) continue;
        if (!liveStall(sessionID, run, binding)) {
          if (!liveStall(sessionID, run, binding, true)) cancelStall(run);
          continue;
        }
        if (!binding.id && binding.attempts < 8 && clock.now() >= binding.next) {
          binding.attempts++;
          binding.next = clock.now() + Math.min(300_000, 5000 * 2 ** (binding.attempts - 1));
          await createStall(binding);
          // Creation is not a decision channel. Poll the bound opaque id on the next tick.
        }
        if (!liveStall(sessionID, run, binding)) {
          if (!liveStall(sessionID, run, binding, true)) cancelStall(run);
          continue;
        }
        if (!validString(binding.id)) continue; // Unconfirmed creation is never a decision channel.
        const decision = decisions.find(d => d?.id === binding.id && d.request_id === binding.requestID &&
          stallStatuses.has(d.status) && Number.isFinite(d.expires_at));
        if (!decision) continue;
        binding.deadline = Math.min(binding.deadline, decision.expires_at * 1000);
        if (decision.status === 'expired' || decision.status === 'cancelled' || clock.now() >= binding.deadline) { cancelStall(run); continue; }
        if (decision.status !== 'wait' && decision.status !== 'stop') continue;
        if (!await inScope(sessionID)) { cancelStall(run); continue; }
        // No await between final live-run/deadline checks and the one-shot interrupt call.
        if (!liveStall(sessionID, run, binding)) {
          if (!liveStall(sessionID, run, binding, true)) cancelStall(run);
          continue;
        }
        cancelStall(run); // Consume before any ambiguous interrupt failure.
        if (decision.status === 'wait') {
          run.remindAt = clock.now() + HOUR;
          run.stalled = false;
        } else {
          await ctx.session.interrupt({ sessionID, resume: false }, { signal: controller.signal });
        }
      } catch { /* stall control failures never grant permissions or replay interrupt */ }
    }
    if (!stopped) { await recoverStalls(); await flushStallCancels(); }
  }
  function permissionText(p) {
    if (!validString(p.action) || !Array.isArray(p.resources) || !p.resources.every(r => typeof r === 'string') ||
        (p.message !== undefined && typeof p.message !== 'string')) return;
    // The whole scope is represented without truncation. Metadata and saved-rule suggestions are not grants.
    const text = `OpenCode · permission\nAction: ${JSON.stringify(p.action)}\nResources: ${JSON.stringify(p.resources)}${p.message ? `\nMessage: ${p.message}` : ''}\nValid for 1 hour. Allow once or reject.`;
    return [...text].length <= 3000 ? text : undefined;
  }
  async function forward(p) {
    if (!validString(p?.id) || !validString(p.sessionID)) return;
    const key = keyOf(p);
    if (finishedPermissions.has(key) || bindings.has(key)) return;
    if (!await inScope(p.sessionID) || stopped || eventOverflow) return;
    if (!runs.has(p.sessionID)) runs.set(p.sessionID, { id: `permission-${p.id}`, active: true, last: clock.now(), episode: 0, parts: new Map() });
    const text = permissionText(p);
    if (!text) { finishedPermissions.add(key); enqueueReport(`ui-${hash(key)}`, 'OpenCode: permission request cannot safely fit in VK. Review the full request in the OpenCode UI. No VK approval buttons were created.'); return; }
    // Retain attempted creation across network failures: identical request_id and earliest local deadline.
    const binding = { request: structuredClone(p), text, deadline: clock.now() + HOUR, cancelled: false };
    bindings.set(key, binding);
  }
  async function syncBindings() {
    for (const [key, binding] of bindings) {
      if (stopped || eventOverflow) return;
      if (binding.cancelled || finishedPermissions.has(key)) { cancel(binding); continue; }
      const p = binding.request;
      if (!await inScope(p.sessionID)) { cancel(binding); finishedPermissions.add(key); continue; }
      const live = await ctx.permission.list({ sessionID: p.sessionID }, { signal: controller.signal });
      if (!Array.isArray(live)) throw Error('Invalid permission list');
      if (!live.some(item => item.id === p.id && item.sessionID === p.sessionID)) { cancel(binding); finishedPermissions.add(key); continue; }
      if (!binding.id) {
        if (clock.now() >= binding.deadline) continue; // Unconfirmed forwarding never auto-rejects.
        if (binding.cancelled || finishedPermissions.has(key) || stopped || eventOverflow) { cancel(binding); continue; }
        await createPermission(binding);
      }
    }
  }
  async function apply(binding, decision) {
    const p = binding.request, key = keyOf(p);
    if (binding.cancelled || finishedPermissions.has(key) || stopped || eventOverflow) return;
    if (!await inScope(p.sessionID)) { cancel(binding); return; }
    const live = await ctx.permission.get({ sessionID: p.sessionID, requestID: p.id }, { signal: controller.signal });
    if (!live || live.id !== p.id || live.sessionID !== p.sessionID || permissionText(live) !== binding.text) { cancel(binding); finishedPermissions.add(key); return; }
    // No await between the final epoch/cancellation/deadline checks and invoking reply.
    if (stopped || eventOverflow || binding.cancelled || finishedPermissions.has(key)) return;
    const reply = clock.now() >= binding.deadline ? 'reject' : decision;
    if (!reply) return;
    finishedPermissions.add(key); // An ambiguous reply failure must not replay a grant.
    cancel(binding);
    await ctx.permission.reply({ sessionID: p.sessionID, requestID: p.id, decision: reply }, { signal: controller.signal });
  }
  async function discover() {
    let cursor;
    const visited = new Set();
    do {
      const result = await ctx.session.list({ directory, parentID: null, limit: 100, ...(cursor ? { cursor } : {}) }, { signal: controller.signal });
      if (!Array.isArray(result?.data)) throw Error('Invalid session list');
      for (const s of result.data) {
        const scoped = await inScope(s.id);
        if (!scoped) continue;
        if (!runs.has(s.id) && Number.isFinite(scoped.time?.busy) && scoped.time.busy > (scoped.time.idle ?? 0)) {
          runs.set(s.id, { id: `busy-${scoped.time.busy}`, active: true, last: clock.now(), episode: 0, parts: new Map() });
        }
        const pending = await ctx.permission.list({ sessionID: s.id }, { signal: controller.signal });
        if (!Array.isArray(pending)) throw Error('Invalid permission list');
        for (const p of pending) await forward(p);
      }
      cursor = result.cursor?.next;
      if (cursor && (!validString(cursor) || visited.has(cursor))) throw Error('Invalid pagination');
      visited.add(cursor);
    } while (cursor && !stopped);
  }
  async function poll() {
    if (stopped || eventOverflow) return;
    if (!registered) { await request('/bridge/register', identity); registered = true; }
    try { await discover(); } catch { /* continue expiry/watchdog for already known work */ }
    try { await syncBindings(); } catch { /* failed forwarding cannot suppress watchdog */ }
    const decisions = await readDecisions('/bridge/decisions', [...bindings.entries()]
      .filter(([key, binding]) => !binding.cancelled && !finishedPermissions.has(key) && clock.now() < binding.deadline)
      .map(([, binding]) => binding.id));
    for (const binding of bindings.values()) {
      if (!binding.id || binding.cancelled) continue;
      const d = decisions.find(d => d?.id === binding.id && d.request_id === binding.request.id && statuses.has(d.status) && Number.isFinite(d.expires_at));
      if (d) binding.deadline = Math.min(binding.deadline, d.expires_at * 1000);
      if (d?.status === 'cancelled') { cancel(binding); continue; }
      if (clock.now() >= binding.deadline || d?.status === 'expired') await apply(binding, 'reject');
      else if (d?.status === 'allowed' || d?.status === 'denied') await apply(binding, d.status === 'allowed' ? 'once' : 'reject');
    }
    await pollStalls();
    if (!stopped) { await recoverPermissions(); await flushCancels(); await flushReports(); }
  }
  async function handle(event, ticket) {
    if (!event || !EVENT_TYPES.includes(event.type) || !validString(event.data?.sessionID)) return;
    const d = event.data, session = await inScope(d.sessionID); if (!session || stopped) return;
    if (event.type === 'permission.asked') {
      await forward(d);
      const run = runs.get(d.sessionID);
      if (run?.active) {
        run.last = clock.now(); run.stalled = false; run.remindAt = undefined;
        run.generation = ticket.sequence; run.invalidated = ticket.sequence < ticket.state.invalidation; run.episode++;
      }
      await poll(); return;
    }
    if (event.type === 'permission.replied') { await flushCancels(); return; }
    if (event.type === 'session.inbox.delivered') {
      const messages = await ctx.session.context({ sessionID: d.sessionID }, { signal: controller.signal });
      if (!Array.isArray(messages)) throw Error('Invalid inbox context');
      const message = messages.find(m => m.id === d.inboxID);
      if (!message || !validString(message.type)) throw Error('Unverified inbox delivery');
      if (message.type !== 'user') return;
      if (stopped || !validString(d.inboxID) || ticket.state.userInboxes.has(d.inboxID)) return;
      ticket.state.userInboxes.add(d.inboxID);
      const old = runs.get(d.sessionID);
      if (old?.id !== d.inboxID) {
        ticket.state.invalidation = Math.max(ticket.state.invalidation, ticket.sequence);
        cancelStall(old);
        runs.set(d.sessionID, { id: d.inboxID, active: true, last: clock.now(), episode: 0,
          generation: ticket.sequence, invalidated: ticket.sequence < ticket.state.invalidation, parts: new Map() });
      }
      return;
    }
    const run = runs.get(d.sessionID); if (!run?.active) return;
    if (event.type.startsWith('session.execution.')) {
      run.active = false;
      const outcome = event.type.split('.').at(-1);
      const text = run.finalID ? [...(run.parts.get(run.finalID) ?? new Map())].sort(([a], [b]) => a - b).map(([, text]) => text).join('') : '';
      enqueueReport(`run-${hash(`${d.sessionID}\0${run.id}`)}`, `OpenCode · ${session.title ?? 'Session'}\n${outcome}${text ? `\n${text}` : ''}`);
      await flushReports(); return;
    }
    // Only subscribed real work events count, never polls, report delivery or repeated status events.
    run.last = clock.now(); run.stalled = false; run.remindAt = undefined;
    run.generation = ticket.sequence; run.invalidated = ticket.sequence < ticket.state.invalidation; run.episode++;
    if (event.type === 'session.text.ended' && validString(d.assistantMessageID) && Number.isInteger(d.ordinal) && typeof d.text === 'string') {
      if (!run.parts.has(d.assistantMessageID)) run.parts.set(d.assistantMessageID, new Map());
      run.parts.get(d.assistantMessageID).set(d.ordinal, [...d.text].slice(0, 3500).join(''));
    }
    if (event.type === 'session.step.started') run.finalID = undefined;
    if (event.type === 'session.step.ended') run.finalID = d.finish === 'stop' || d.finish === 'length' ? d.assistantMessageID : undefined;
  }
  const api = {
    clientID,
    async start() {
      if (started || stopped) return; started = true;
      await api.tick();
      if (config.autoSchedule && !stopped) {
        const schedule = () => { timer = setTimeout(async () => { await api.tick(); if (!stopped) schedule(); }, 5000); timer.unref?.(); };
        schedule();
        if (typeof ctx.event?.subscribe !== 'function') throw Error('VK bridge requires OpenCode V2 event.subscribe');
        streamTask = (async () => {
          let pendingEvents = 0;
          while (!stopped) {
            try { for await (const event of ctx.event.subscribe({ types: EVENT_TYPES, signal: controller.signal })) {
              if (stopped) break;
              if (eventOverflow) continue;
              if (pendingEvents >= 256) {
                // Never backpressure the reader behind a dangerous decision lookup.
                // On overload, globally fail closed until reload instead of retaining
                // unbounded payloads or acting after possibly dropped invalidations.
                eventOverflow = true;
                for (const run of runs.values()) { run.invalidated = true; cancelStall(run); }
                for (const binding of bindings.values()) cancel(binding);
                continue;
              }
              pendingEvents++;
              // handleEvent performs critical invalidation synchronously, before queuing.
              void api.handleEvent(event).catch(() => {}).finally(() => { pendingEvents--; });
            } }
            catch { /* bounded reconnect delay; never log event data */ }
            if (!stopped) await new Promise(resolve => { const t = setTimeout(done, 5000); function done() { clearTimeout(t); controller.signal.removeEventListener('abort', done); resolve(); } controller.signal.addEventListener('abort', done, { once: true }); });
          }
        })();
      }
    },
    tick: () => serial(async () => { try { await poll(); } catch { /* fail closed; next scheduled tick retries */ } }),
    handleEvent(event) {
      if (stopped || eventOverflow || !EVENT_TYPES.includes(event?.type) || !validString(event.data?.sessionID)) return Promise.resolve();
      // Reserve replay IDs synchronously, including deliveries queued behind a lookup.
      if (validString(event.id)) { if (seen.has(event.id)) return Promise.resolve(); seen.add(event.id); }
      const state = sessionActivity(event.data.sessionID);
      const ticket = { state, sequence: ++state.sequence };
      if (event.type === 'session.inbox.delivered') {
        // Unknown message type gates decisions without destroying the current control.
        state.inbox.add(ticket.sequence);
      } else if (event.type !== 'permission.replied') {
        state.invalidation = ticket.sequence;
        const run = runs.get(event.data.sessionID);
        if (run) { run.invalidated = true; cancelStall(run); }
      }
      // Invalidate immediately even if a permission.get call is currently in flight.
      if (event?.type === 'permission.replied') {
        const key = `${event.data?.sessionID}\0${event.data?.requestID}`;
        finishedPermissions.add(key); const binding = bindings.get(key); if (binding) cancel(binding);
      }
      return serial(async () => {
        try { await handle(event, ticket); }
        catch {
          // Failed verification is not evidence that an inbox delivery was irrelevant.
          if (event.type === 'session.inbox.delivered') {
            state.invalidation = Math.max(state.invalidation, ticket.sequence);
            const run = runs.get(event.data.sessionID);
            if (run) { run.invalidated = true; cancelStall(run); }
          }
        } finally { state.inbox.delete(ticket.sequence); }
      });
    },
    async stop() {
      if (stopped) return; stopped = true; clearTimeout(timer);
      for (const binding of bindings.values()) cancel(binding);
      for (const run of runs.values()) cancelStall(run);
      controller.abort();
      const cleanup = new AbortController();
      let deadlineTimer;
      const deadline = new Promise(resolve => { deadlineTimer = setTimeout(() => { cleanup.abort(); resolve(); }, 5000); });
      try {
        await Promise.race([deadline, (async () => {
          if (registered) {
            await flushCancels(cleanup.signal);
            await flushStallCancels(cleanup.signal);
          }
          await queue;
          if (registered && !cleanup.signal.aborted) {
            await recoverPermissions(cleanup.signal);
            await flushCancels(cleanup.signal);
            await recoverStalls(cleanup.signal);
            await flushStallCancels(cleanup.signal);
          }
          await streamTask;
        })()]);
      } finally {
        clearTimeout(deadlineTimer); cleanup.abort();
        // A genuinely late create still retains its binding and can enqueue its id.
        retiredPermissions.clear(); retiredStalls.clear(); activity.clear();
        bindings.clear(); runs.clear(); reports.clear(); seen.clear();
      }
    },
  };
  return api;
}
