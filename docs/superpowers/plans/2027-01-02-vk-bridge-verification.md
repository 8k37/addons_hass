# VK bridge verification — 2027-01-02

Current implementation tested through designated `commands.run_process` MCP on Windows, at `C:/Temp/vk-bridge-20270102/source`. Source archive excluded `.git`, `node_modules`, `__pycache__`. Local server used solely for transferring source was stopped afterward. No production addon changes, enabling, deployment, push or production database access.

## Subsequent review — fixes verified

Independent read-only review found three additional issues: serialized production event consumption could delay stale-stop invalidation; unbounded retained decision history could exceed the transport response limit; ambiguous/late permission creation was not recovered/cancelled on shutdown. Fixes were included in the final transferred snapshot and re-verified through Windows MCP. Production subscription regressions cover unrelated queued work followed by progress/new inbox during a blocked stop lookup. Both channels query only active IDs in chunks of at most 50. Permission cleanup covers lost/late creation responses and the shared five-second shutdown budget. Over 256 outstanding subscription handlers triggers fail-closed mode until plugin reload. These tests do not replace live deployment acceptance testing.

## Fresh results

- Node v26.12.0; Python 3.14.8; existing remote requests/PyYAML used.
- Final snapshot `python -m unittest discover -s vkbot/tests`: **56 passed**.
- Plugin `npm ci --ignore-scripts`: passed on earlier snapshot (dependencies installed remotely only); manifest/lock unchanged in the final fixes, existing remote installation reused.
- Final snapshot plugin `npm test`: **77 passed**, including stall snooze, immediate permissions during snooze, once-only interrupt, expiry, inbox verification/replay races, actual subscription invalidation/overload, retained-history transport/chunking, ambiguous permission/stall creation recovery and late cancellation.
- Plugin `npm run typecheck`: passed against pinned `@opencode/plugin@2.7.0`.
- `node --test opencode/tests/packaging.test.mjs`: **3 passed**.
- Python `py_compile` for five bot/test files: passed.
- PyYAML parsing of 18 addon/config/translation/workflow files: passed.
- Git for Windows bash `-n` on each addon service script separately: passed.

## Limitations / remaining release concerns

- `npm audit --omit=dev --json` exits 1: 21 moderate, 1 high dependency findings. Transitive packages are pulled by the pinned SDK. High finding is `tar`; others involve SDK utility/npm dependency tree (`glob`, `minimatch`, etc.). Audit reports no automatic fix for several SDK-chain findings. No blind major-version overrides or SDK substitutions were applied; dependency remediation/reachability review remains required before production rollout. Functional tests are not a clean security audit.
- Audit follow-up on the same remote installation confirmed `tar@7.5.24` is reached through `@opencode/plugin@2.7.0 → @opencode/util@2.7.0 → pacote@21.5.1` (also via arborist/run-script/node-gyp). Its parents require tar 7.x; npm's reported available tar fix does not establish that a normal compatible update clears it. No override to tar 8 was applied. The bridge itself neither accepts nor extracts archives, but this observation is not proof that the host/package-loading path is unreachable; do not mark the production risk resolved.
- Not an image build or a live Home Assistant/VK end-to-end test. Linux addon runtime, actual community Long Poll permissions and delivery still need activation testing.
- General model questions/free-text answers are not implemented: only real permission requests and stall wait/stop callbacks are supported. No new tasks are accepted from VK.
- Notification does not pause execution. SDK interrupt has no atomic run-ID precondition; local run/episode checks reduce but cannot eliminate the final concurrent-run race.
- On total network failure, stale visible VK keyboards can remain until expiry/new epoch even though local stale actions cannot execute. Creation recovery/cancellation is bounded.
- Final source transfer included the DOCS clarification and all executable fixes. Only this verification record was updated after the final transfer; executable source matches the tested snapshot.
- Local `git diff --check` passed after final transfer; no local builds, tests or dependency installation were performed.
