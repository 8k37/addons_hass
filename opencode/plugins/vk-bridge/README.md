# Private VK bridge (OpenCode V2 2.7.0)

Disabled by default. Sends final public assistant responses, generic completion/error status,
and stall alerts after 30 minutes without real progress. Stall alerts offer **Continue
waiting** / **Stop task**, separate from permission controls. Continue waiting snoozes
only stall reminders for one hour from acceptance; it does not resume or authorize
anything. Sending the alert **does not pause the active process**. For real pending
permissions, offers allow **once** / reject, with an independent fixed 3600-second deadline.
There is no arbitrary VK prompt/task submission, no free-text question answering,
no `always`, and no permission-rule changes.

**Privacy:** final public answers and complete permission action/resource descriptions
leave OpenCode and are sent to the configured private VK recipient. Reasoning, context,
user prompts, tool input/output, native provider data and raw errors are not reports.
Use a trusted bot and recipient. This does not use the bot's public `/send` queue.

## Install / register manually

The add-on packages this directory at `/opt/opencode/plugins/vk-bridge`. For standalone
installation, copy the whole directory to a persistent absolute path and run:

```sh
cd /absolute/path/to/vk-bridge
npm ci --omit=dev --ignore-scripts
```

Use the V2 plural `plugins` array in the selected OpenCode `opencode.json(c)`; merge
this entry with existing plugins/settings rather than overwriting them:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": ["/opt/opencode/plugins/vk-bridge/index.ts"]
}
```

OpenCode watches configuration changes; `/reload` forces plugin reload. Changing the
server process environment requires your normal service lifecycle procedure. This plugin
does not edit live configuration or contact the bot until explicitly enabled.

Configure the **OpenCode server process**, not just the CLI environment:

```sh
VK_BRIDGE_ENABLED=true
VK_BRIDGE_URL=http://192.168.88.254:8099
VK_BRIDGE_API_TOKEN=<same-private-API_TOKEN-as-the-bot>
VK_BRIDGE_DIRECTORY=/absolute/selected/workspace
VK_BRIDGE_ALLOW_PRIVATE_HTTP=true
# Optional stable disambiguator for independent servers using the same directory:
VK_BRIDGE_INSTANCE=home-server
```

`8099` is an example: use the bot's configured HTTP port. The example address is
configuration only; tests do not contact it. Ordinary HTTP is allowed on loopback, or
on a **literal RFC1918 IPv4 address only with explicit trusted-LAN opt-in**. Otherwise
use verified HTTPS. Redirects, URL credentials and query tokens are rejected. Do not
expose this HTTP API on an untrusted LAN or the Internet. DNS private-network names
are intentionally not accepted for plain HTTP. Bot configuration must independently
enable the bridge, set the sole group/user IDs and require its nonempty `API_TOKEN`.
The add-on supplies `VK_BRIDGE_DIRECTORY` from its selected workspace when configured.

Equivalent explicit plugin options are `enabled` (boolean), `url`, `apiToken`,
`directory`, `allowPrivateHttp` (boolean), `instance`; options override environment.
Keep tokens in environment/secrets, not committed plugin configuration. Omission never
enables the plugin; the string `"false"` cannot enable it. Only exact canonical
absolute directory equality is accepted (symlinks resolved), not prefixes, nested
folders, other worktrees, or sessions with a `parentID`. Do not load two bridge copies
with the same directory/instance: their fresh epochs intentionally supersede each other.

## Verified V2 mappings

Consulted on 2027-01-02:

- https://opencode.ai/docs/build/plugins/server — `Plugin.define`, cleanup return,
  `ctx.event.subscribe({types, signal})`, V2 event `data` (not V1 `properties`).
- Published npm `@opencode/plugin@2.7.0` actual declarations:
  `dist/promise/plugin.d.ts`, `session.d.ts`, `permission.d.ts`, `event.d.ts`;
  transitive `@opencode/client@2.7.0/dist/promise/generated/types.d.ts` and
  `@opencode/schema@2.7.0/dist/session-event.js`.

`ctx.permission.list({sessionID})` returns pending requests directly;
`get({sessionID,requestID})` returns the current request;
`reply({sessionID,requestID,decision:'once'|'reject'})` performs the decision.
Request fields are `id`, `sessionID`, `action`, `resources`, optional `message`.
`permission.asked.data` is the request, `permission.replied.data.requestID` invalidates it.
Session scope comes from `ctx.session.get({sessionID}).location.directory` / `parentID`.
Initial pending requests are discovered through `session.list` then per-session
`permission.list`. Busy roots also seed the watchdog.

**Important API difference:** although the HTTP client exposes `session.message.get`,
the 2.7.0 plugin's `SessionDomain` does **not**. This implementation uses the documented
`ctx.session.context({sessionID})` only on `session.inbox.delivered` to verify the
referenced message has `type:'user'`. It never sends that context to the bot, never
fetches it on polling, and does not use a guessed V1 fallback. Unfortunately V2 2.7.0
has no narrower plugin method to retrieve just that message's type.

Final response text is assembled only from `session.text.ended.data.text` for the last
assistant step ending in `stop` or `length`. `session.step.started` clears an older
candidate. Execution succeeded/failed/interrupted closes that user run. Idle events
alone cannot resend old answers. Reasoning events are **not subscribed to**. Tool
progress/success/failure counts as real progress, but its payload is never reported.
The typed adapter deliberately exposes no prompt/generate methods to the core.

The verified V2 stop operation is `ctx.session.interrupt({sessionID, resume:false})`,
not `abort`. It is exposed by the pinned plugin's `SessionDomain`; its input and
adapter binding are checked against the SDK declarations. The documented result is
`{interrupted:boolean}`. A stop decision is consumed before calling interrupt, so an
ambiguous failure never blindly retries. The API has no atomic run-ID precondition:
a new execution starting between the last local validation and OpenCode processing
the interrupt is a narrow unavoidable race. Do not treat local checks as an atomic
compare-and-interrupt guarantee.

## Lifecycle / safety choices

- `client_id` is a stable SHA-256 of canonical directory plus explicit instance label;
  `instance_id` is fresh per load. Idempotent registration precedes forwarding and
  polling. New registration cancels the old epoch on the bot. Old binding IDs cannot
  authorize the new load.
- Requests are retried with identical IDs and an earliest-local deadline. Bot expiry
  can shorten but never extend that deadline. The current session, original live
  request ID and full displayed scope are checked again before replying. The clock,
  stop flag and external invalidation are checked immediately before calling `reply`.
- Only **confirmed forwarded** requests auto-reject on expiry. Oversized (>3000 code
  points) or structurally unsupported descriptions produce a generic UI notice with
  no keyboard and no auto-rejection. An unconfirmed creation that reaches its local
  deadline stays blocked in OpenCode; inspect the UI after an outage.
- Network/malformed responses never grant. Ambiguous OpenCode reply failures are not
  retried: this avoids duplicate approval, leaving manual UI inspection as fallback.
  External permission replies cancel VK bindings immediately on their public event
  or the next live-state poll. The OpenCode API has no atomic compare-and-reply token;
  a concurrent UI decision between final get and reply is resolved by OpenCode's own
  pending-request semantics, not inferred from agent text.
- An attempted permission creation is retained even when the server committed but its
  response was lost/aborted. After external resolution or shutdown, at most two
  idempotent recovery attempts use the original request ID and displayed text solely
  to recover and cancel its opaque ID. Known permission cancellation has at most
  three attempts with backoff. Late successful creation responses also cancel their
  exact ID, including after shutdown; they never authorize a request. As with stalls,
  total network loss can leave queued/private VK controls until expiry/new epoch.
- Both `GET /bridge/decisions` and `GET /bridge/stall-decisions` are polled with
  `client_id`, `instance_id`, and `ids=<comma-separated opaque IDs>`. Only locally
  known active binding IDs are queried, in chunks of at most 50; empty sets skip
  polling entirely. There is no unfiltered-history fallback. Each chunk still uses
  the bounded HTTP transport, and a failed chunk does not suppress other chunks or
  local expiry handling. Ambiguous/unconfirmed creation never becomes a decision
  channel; new permissions still forward immediately and retain independent deadlines.
  The bot must support the additive `ids` filter (empty `ids` returns no decisions).
- The production subscription reader does not await serialized event handlers, so
  progress/new inbox invalidation runs even behind unrelated queued work while a stop
  lookup is blocked. At most 256 subscription handlers can be outstanding. Overload
  globally disables forwarding/decision actions until plugin reload, invalidates
  current controls, and keeps draining without retaining more event payloads. This
  fail-closed fallback avoids both unbounded handler memory and acting after dropped
  invalidations; it is not an automatic recovery/resume mechanism.
- Watchdog checks every 5 seconds; the 30-minute threshold uses an injected clock in
  tests. Pending permissions and already-busy root sessions seed observation on load.
  For a pre-existing run, the 30-minute observation window starts at plugin load,
  avoiding claims about unseen historical progress. A real progress event starts a
  new stall episode. Polls, status chatter, bridge report retries and notifications
  themselves do not reset progress. Real progress, completion, a new run, or reload
  invalidates old stall buttons. Incoming progress invalidates them synchronously
  even if a scope lookup is in flight. Real progress clears snooze and starts a new
  normal 30-minute observation window. New permission requests forward immediately,
  independently of stall snooze, and keep their own one-hour deadlines.
- Stall controls use `POST /bridge/stalls {client_id,instance_id,request_id,text}`,
  `GET /bridge/stall-decisions?client_id=...&instance_id=...`, and
  `POST /bridge/stall-cancel {client_id,instance_id,id}`. Create returns
  `{ok:true,id,status,expires_at}`; polling returns `{ok:true,decisions:[{id,
  request_id,status,expires_at}]}`. The separate statuses are `pending`, `wait`,
  `stop`, `expired`, `cancelled`; TTL is 3600 seconds. Callbacks are bot-owned
  `{stall:<opaque id>,decision:'wait'|'stop'}`. The plugin checks opaque ID, request
  ID, active local epoch/run/episode, scope and earliest deadline before consuming.
  Expiry, cancellation and unanswered controls never automatically stop, resume,
  authorize, or generate repeated reminders. Accepted wait decisions allow a fresh
  reminder/binding after one hour; accepted stop decisions attempt interruption once.
  Active creation retries retain the same request ID, text and earliest deadline,
  with up to 8 attempts and exponential backoff. After invalidation, at most two
  additional idempotent attempts recover an ambiguous creation's opaque ID for
  cancellation; a new request ID is never minted for recovery. Known stall cancellation
  has at most three attempts. A late create success after invalidation/shutdown queues
  cancellation of that exact opaque ID. Total network loss can leave stale VK buttons
  visible until bot expiry or next epoch registration; local validation prevents a
  stale stop from executing. Reload invalidates old controls and starts a fresh
  observation window for already-busy/pending work; snoozes are not preserved.
- An incoming inbox delivery temporarily gates stall decisions while V2 context verifies
  its message type. An assistant delivery or replay of an already observed user inbox
  preserves the current run/control; a genuine new user inbox invalidates it. Independent
  activity generations prevent irrelevant verification from undoing later progress or
  completion. Failed verification fails closed until later genuine activity.
- Report IDs are deterministic by session/user-message ID, or stall episode/run;
  the bot deduplicates them across retries/reloads. Live replay IDs are deduplicated.
  A reload does not reconstruct/resend an old final response; it only reports newly
  observed user runs, plus generic pending/busy watchdog alerts.
- Report retries: 8 attempts, exponential delay from 5 seconds to 5 minutes; permission
  polling/registration retries use the fixed 5-second poll interval. Each HTTP call
  has a 5-second timeout, 64-KiB response cap and redirect refusal. All routes carry
  `X-Api-Token` in the header only. No content, URLs, tokens or exceptions are logged.
- Cleanup aborts event subscription and in-flight HTTP and clears scheduled polling.
  Queue draining, recovery and cancellation share a five-second shutdown wait budget;
  cleanup does not wait indefinitely for an abort-ignoring SDK/transport. A create
  response arriving even after that budget can trigger a final bounded cancellation
  attempt, without restarting observation, recovery or a recurring timer. If the bot
  is offline, expiry and next epoch registration remain the authority; no offline
  approval occurs.

## Development / tests

Requires Node >=22.19 for the pinned SDK dependencies (core `node:test` tests also run
on the harness's Node 20.15). No VK secrets, real network calls, service enablement,
pushes or deployments are involved. Repository policy requires running builds/tests
through the designated MCP environment, not this local workspace. Run the following
only in that approved environment (do not install dependencies locally):

```sh
cd opencode/plugins/vk-bridge
npm ci --ignore-scripts
npm test
npm run typecheck
```

`bridge.mjs` exports `createBridge({ctx, options, env, clock, http, canonicalize,
instanceID, fetch})` for contract tests. `http(path,{method,body,headers,signal})`
returns parsed JSON; omit it for the bounded fetch transport. `clock.now()` is epoch
milliseconds; bot `expires_at` is epoch seconds. `options.autoSchedule:false` permits
explicit `start()`, `handleEvent(event)`, `tick()`, `stop()` in tests. The `.d.mts`
contract plus typed `index.ts` checks the V2 adapter against the exact pinned SDK;
tests execute the real ESM core. `skipLibCheck` skips upstream declaration internals,
not adapter method/input/event-name checking.

Initial TDD run: 16 failures against the empty bridge; implementation made them green.
Additional regression tests were observed red for outage-suppressed watchdog,
report-retry backoff, already-busy watchdog, strict enabled boolean and stale final
candidate clearing before fixes.

For the stall-control extension, 16 new tests were observed failing against the old
notification-only core, then passing after implementation, before the MCP-only test
policy was supplied. A subsequent combined baseline of **61 plugin tests and the
adapter typecheck passed on Windows Node 26 through the designated MCP environment**.
That baseline predates the latest nonblocking subscription/overload, filtered decision
history, and ambiguous permission-creation cleanup fixes. The final combined snapshot
was then verified through Windows MCP: **77 plugin tests, 56 bot tests, 3 packaging
tests and the adapter typecheck passed**. See the repository verification record for
remaining dependency audit findings and runtime limitations. Live
end-to-end VK delivery still requires an explicitly configured bot, Bots Long
Poll/message_event access and an enabled plugin.
