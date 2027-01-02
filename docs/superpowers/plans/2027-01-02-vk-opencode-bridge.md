# VK OpenCode Bridge Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver private VK reports and one-time decisions on real OpenCode permission requests, with a one-hour deadline.

**Architecture:** Python bot owns a separate private SQLite outbox and receives Bots Long Poll callbacks. OpenCode V2 plugin polls the authenticated bot bridge API and replies only to matching live permission requests. No new prompts, no bot access to OpenCode credentials.

**Tech Stack:** Python stdlib SQLite/unittest + requests; OpenCode V2 Plugin.define; JavaScript ESM core and node:test.

**Spec:** ../specs/2027-01-02-vk-opencode-design.md

## Global Constraints

- One-hour timeout, once/reject only, stale external decisions invalidate VK buttons.
- Only exact canonical selected directory and root sessions; private/public queue separation.
- Mandatory header token; disabled by default; no secrets logged; no deployment/push without safe access.
- Work on feat/vk-opencode-bridge. In-place branch preserves existing untracked design; no additional worktree pending consent.
- Execute now as requested by user; independent bot and plugin files can be implemented in parallel against the contract below. No further design approval loop.

## Review Focus

- An allowed callback retrieved after expiry or plugin restart must never approve a live request.
- Public queue/SSE/HA events must not expose bridge reports or permission text.
- Callback user/peer/payload and repeat events must not permit forged or repeated authorization.
- Only final public assistant text is reportable; child/foreign-folder/private reasoning is excluded.
- Bot network outage, plugin unload and mismatched OpenCode API must fail closed.

## Shared HTTP contract (all /bridge routes require nonempty X-Api-Token, no query-token auth)

Bot options: bridge_enabled=false, bridge_group_id=0, bridge_user_id=0; same user ID is peer. API_TOKEN required when enabled. Fixed TTL 3600 seconds, enforced by bot and rechecked by plugin.

- POST /bridge/register {client_id, instance_id}: register plugin epoch; new instance cancels previous outstanding decisions/outbox for client; same instance idempotent. Returns {ok:true}.
- POST /bridge/requests {client_id,instance_id,request_id,text}: idempotent per client/instance/request_id, creates private keyboard message. Returns {ok:true,id,status,expires_at}. Bot-generated random id binds callback; text limit 3000 (reject over-limit, no truncation).
- GET /bridge/decisions?client_id=...&instance_id=...: returns {ok:true,decisions:[{id,request_id,status,expires_at}]}; statuses pending/allowed/denied/expired/cancelled; stale instance returns 409.
- POST /bridge/cancel {client_id,instance_id,id}: invalidates pending/allowed/denied binding; idempotent terminal.
- POST /bridge/report {client_id,instance_id,report_id,text}: private plain text outbox, deduplicated per client/report_id across plugin restarts; 3500 characters max. Returns {ok:true}.
- Decision routes (permissions and stalls) additionally accept optional `ids=<comma-separated opaque binding IDs>`, maximum 50 IDs. Explicit empty `ids` returns no decisions; absent preserves legacy behavior. Validate format/count/duplicate parameter and SQL-filter by client, instance and IDs. Plugin must poll only active known IDs in chunks of 50, avoiding retained-history response overflow while preserving already-recorded decisions. Never send token in query.
- Errors {ok:false,error:<generic>}, proper 400/401/409/413/503. No public bridge status route.
- Callback action payload {bridge:<bot-generated id>,decision:"once"|"reject"}; only configured user and peer. No arbitrary text commands.
- Store bindings private from all existing /send, /queue, /api/events, HA notifications. Separate delivery loop uses same VkApi, no HA events. Random IDs stable for retries. Bounded attempts/backoff and retention, safe exception logs. Bots Long Poll validates events; STOP-aware lifecycle.

## Stall-control extension (user clarification)

- After 30 minutes without real progress, send a private stall control with «Продолжить ждать» / «Остановить задачу». A notification does not itself pause execution.
- Dedicated routes, authenticated like all bridge routes: POST /bridge/stalls {client_id,instance_id,request_id,text} returns {ok:true,id,status,expires_at}; GET /bridge/stall-decisions?client_id=...&instance_id=... returns {ok:true,decisions:[{id,request_id,status,expires_at}]}; POST /bridge/stall-cancel {client_id,instance_id,id} returns {ok:true}.
- Separate binding type and callback {stall:<opaque bot id>,decision:"wait"|"stop"}; statuses pending/wait/stop/expired/cancelled. Fixed one-hour decision TTL. Same epoch invalidation, strict user/peer validation, atomic decision, private outbox and bounded retention as permissions; never interchange permission/stall callbacks.
- Accepting wait delays the next stall reminder for one hour; real progress resets the episode to the standard 30-minute interval. New permission requests bypass this snooze and keep independent deadlines. General model questions/free-text answers are not part of the existing permission contract.
- Stop revalidates current root-session scope, active run and episode, then attempts the verified SDK operation ctx.session.interrupt({sessionID,resume:false}) once, without retrying ambiguous results. SDK lacks atomic run-ID precondition; document this race honestly.
- Progress, completion, replacement run or reload invalidates controls; expiry/no reply never interrupts/resumes/authorizes automatically. No repeated spam for an unanswered episode.
- [ ] Add bot routes/storage/keyboards and isolation/expiry/replay tests.
- [ ] Add plugin snooze and interrupt adapter with clock-injected tests, including immediate permissions during snooze.
- [ ] Verify integration contract and refresh docs/security review.

## Task 1: Private bot bridge

**Files:** create vkbot/rootfs/app/bridge.py, vkbot/tests/test_bridge.py; modify vkbot/rootfs/app/vkbot.py, vkbot/config.yaml, vkbot/rootfs/etc/s6-overlay/s6-rc.d/vkbot/run, vkbot/DOCS.md.

**Interfaces:** consumes existing VkApi.call and STOP; produces authenticated contract above.

- [ ] Write unittest cases for idempotency, new epochs invalidating unapplied grants, expiry, callbacks, authentication, isolation and retry/retention.
- [ ] Run tests and observe missing implementation failure.
- [ ] Implement private store, API handling, delivery and Long Poll; integrate without changing normal sending.
- [ ] Run Python unittest and compile validation; bump VK bot version and document setup and privacy.

## Task 2: OpenCode V2 plugin

**Files:** create opencode/plugins/vk-bridge/{package.json,index.ts,bridge.mjs,bridge.test.mjs,README.md}.

**Interfaces:** consumes ctx.permission.list/get/reply, ctx.session.get/context, ctx.event.subscribe plus HTTP contract above. Produces Plugin.define default export with cleanup and verified V2 adapters.

- [ ] Inspect exact installed 2.7.x plugin types and documentation before selecting event field mappings.
- [ ] Write node:test cases using real bridge core and stubbed transport/domain dependencies: time, external decisions, reload, foreign/child sessions, malformed responses, no prompt methods, private-text exclusion, retries, run deduplication.
- [ ] Run test command and observe missing behavior failure.
- [ ] Implement core and thin typed V2 plugin adapter. Configure via explicit options/env, no defaults enabling external traffic. Check API compatibility on load.
- [ ] Run node tests, TypeScript check against pinned SDK, and document manual plugin registration.

## Task 3: Add-on packaging and integration verification

**Files:** modify opencode/Dockerfile, opencode/config.yaml, opencode/rootfs/etc/s6-overlay/s6-rc.d/opencode/run, opencode/DOCS.md, translations as needed; .github/workflows/lint.yml.

**Interfaces:** packages Task 2 plugin in image, optional environment-based bridge configuration without overwriting user config/plugins.

- [ ] Write/execute packaging smoke checks before changes. Keep plugin default disabled; retain safe manual opt-in if auto-install is unsafe.
- [ ] Ship plugin reproducibly; add CI for both new test suites; bump affected add-on versions.
- [ ] Run all new tests plus existing Python/YAML validation and shell syntax checks.
- [ ] Obtain fresh security/correctness review; reproduce important findings in failing tests, fix and rerun suites.
- [ ] Report files/branch and verification results honestly. A running instance is not updated until deployment is actually performed; full IP/access and missing VK identity settings are activation prerequisites, not reasons to block code implementation.
