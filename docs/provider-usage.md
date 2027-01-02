# Provider usage

Open **Usage** from the workspace sidebar to see account quota windows and their
reset times. The page also works at `/usage`, including on paired remote devices.
It opens over the workspace, preserving active conversations. Conversation token
totals and context capacity remain in each thread's **Token usage** control.

## Coordination measurements

Choose **Usage → Coordination** to compare Agent Coord tool payloads over 7, 30,
or 90 days with the preceding equal-length period. The page separates generated
arguments/commands, returned tool payloads, and the lifecycle-report portion of
checkpoint arguments. It shows daily totals, calls, observed turns, operation
breakdowns and argument-size median/p95. A turn here means a native turn with a
measured coordination call, not a completed user task or an independently judged
outcome. Changes between periods are descriptive, not causal savings estimates.

The first version indexes retained Codex `McpToolCall` records and literal,
standalone `agent-coord` CLI commands. Other providers, compound shell commands,
and inherited events from another native thread are excluded. Coverage reports
missing, malformed, oversized, and unreadable records. No prompt or tool-result
bodies are copied into the derived metrics database. Native histories and the
coordination database are read-only sources.

MCP arguments are serialized as compact, sorted JSON; CLI commands use their
captured text, and responses count text content blocks. This provides a stable
comparison measure rather than reconstructing the model's exact output format.
Payload sizes are not billed input/output tokens: programmatic calls can filter
or discard tool results, and execution-program wrappers, schemas, replayed
context, cache behavior, and hidden reasoning have separate costs. Optional
`tiktoken` measurements use a fixed
`o200k_base` encoding; UTF-8 bytes remain available without that dependency.
Unavailable token counts stay unknown. Changing the tokenizer identity rebuilds
derived measurements, so byte and token methods are never silently mixed.

Opening the page reads a bounded cached snapshot. Its initial empty state or an
explicit Refresh starts one low-priority child process, with resumable byte/time
budgets and a three-minute refresh limit. Repeated tabs share that work. The
collector sleeps between work slices, stores offsets in a separate derived
database, and never runs on provider-event or HTTP threads. GET requests do not
start workers; the dashboard polls only while collection is running and the page
is visible. A partial refresh can be continued with Refresh. Collection stops
when the backend closes. It does not create agent turns or make model requests.
On macOS, the worker also uses the system background scheduling and throttled
disk-I/O policy so interactive app work takes precedence over history reads.

`GET /api/browser/coordination-metrics?days=30` returns the cached report;
authenticated `POST /api/browser/coordination-metrics/refresh` with `{}` requests
a refresh. Both inherit the backend's workspace boundary. No request can choose
an interpreter, database, or transcript path. Derived state lives beside the
coordination database in `.<database-name>.coordination-metrics/` and can be
recreated from retained source histories.

The core runtime remains dependency-free. To enable reference-tokenizer counts
for the default local database, an administrator can prepare the optional worker
environment once:

```bash
metrics_dir="$HOME/.local/state/agent-coord/.state.sqlite3.coordination-metrics"
python3 -m venv "$metrics_dir/python"
"$metrics_dir/python/bin/python" -m pip install tiktoken==0.14.0
TIKTOKEN_CACHE_DIR="$metrics_dir/tokenizer-cache" \
  "$metrics_dir/python/bin/python" -c 'import tiktoken; tiktoken.get_encoding("o200k_base")'
```

The worker never installs packages or downloads missing tokenizer tables.
`AGENT_COORD_METRICS_PYTHON` can select an existing absolute Python executable;
`TIKTOKEN_CACHE_DIR` can select a prewarmed local vocabulary cache. Missing setup
falls back to clearly labelled byte measurements. For a custom coordination
database, use its adjacent derived directory instead of the default path above.

For regression validation, `scripts/measure_coordination_metrics.py --snapshot
<retained-database> --output <report.json> --check` runs the existing foreground
latency workload with collection disabled/enabled against a disposable native
history fixture. Use the same Python/SQLite version and frozen source for both
runs, and keep failed baseline reports. `--workload database --fixture-mib 256
--seconds 20` also compares the unchanged writer-admission gate with collection
off/on and 20 cached snapshot reads per second. This isolated result does not
replace large-history HTTP acceptance. The existing database contention gate remains required. Compare
matched task sets and checkpoint usefulness separately when evaluating an actual
token-reduction change.

## Account limit sources

Account limits are read from Codex, Claude, Antigravity, Kimi, and Muse.
A provider can omit a window or its percentage;
missing values never become zero or an unlimited allowance. A passed reset time
does not imply the account has reset until the provider reports a new reading.

Agents can query the same runtime cache with `agent-coord thread provider-limits
--client codex --wait 30` (also `claude`, `antigravity`, `kimi`, and `muse`).
The command refreshes subject to the same minimum interval and returns the
provider's state, windows, observation time, and stale flag. Use `thread models`
to discover advertised models separately: shared quota windows are not proof
of individual model availability. Unknown or stale readings and passed reset
times do not establish availability. The running app executes the request; queued
receipts can be checked with `thread request-status`.

## Collection

- **Codex:** existing app-server connection, `account/read` followed by
  `account/rateLimits/read`. Supports multiple metered buckets and uses returned
  window durations. API-key accounts do not expose subscription quotas.
- **Claude:** current Claude Code access token from `.credentials.json` under
  `CLAUDE_CONFIG_DIR` or `~/.claude`; default macOS installations use the
  `Claude Code-credentials` Keychain item. `CLAUDE_CODE_OAUTH_TOKEN` is honored,
  although some tokens cannot read usage. Reads `/api/oauth/usage`; no model
  request or token rotation. An expired sign-in must be refreshed by Claude Code.
  Like RF conversations, the collector ignores an inherited `ANTHROPIC_API_KEY`
  in favor of the Claude Code sign-in. Custom API-base and cloud provider
  configurations show unavailable subscription quotas.
- **Antigravity:** when conversations run on the agy CLI (`agy acp`, the default),
  `agy usage --json`, which reads the same agy CLI sign-in. For consumer Google
  AI plans, `retrieveUserQuotaSummary` returns only the Claude and GPT pool; agy
  assembles the Gemini pools itself, so the endpoint alone misses `gemini-5h` and
  `gemini-weekly`. With the standalone ACP server, RF's profile `acp_token.json`,
  an in-memory Google access token, and `retrieveUserQuotaSummary` with the
  profile's project ID (`loadCodeAssist` supplies a missing project). Gemini and
  Claude/GPT pools stay separate. Both sources omit a zero remaining fraction
  (proto3), so a listed bucket without one is reported as 100% used. After a
  mid-window refill agy can briefly report slightly more than a full allowance;
  a remaining fraction above 1 and up to 1.05 is reported as 0% used. Any other
  fraction outside 0 to 1 is reported as unknown usage and recorded, at most
  once an hour for each bucket and reason, in
  `.state.provider-limits-failures.jsonl` beside the coordination database
  (time, bucket and reason only). A bucket marked `disabled` does not currently
  apply, such as the 5-hour Claude and GPT limit while its weekly limit is
  exhausted: its window carries `disabled: true` and a null `used_percent`, and
  the Usage page shows "Not applicable". The collector never changes the
  runtime's credential file.

  The agy card also displays the last recorded Google AI credit balance and
  the local time it was recorded. Record a new balance from your terminal with
  the following command.

  ```sh
  agy -p /credits --output-format json | agent-coord antigravity record-credits
  ```

  Ribbon Field stores only the count and timestamp beside its database.
  Quota refreshes preserve the balance's original timestamp.
  **View credit activity** opens the current balance and history in Google One.
  The app reads this local record because Google does not expose consumer credit
  balances over ACP. [Google's ACP guidance](https://discuss.ai.google.dev/t/tos-clarification-read-only-agy-p-usage-credits-from-acp-clients-or-native-quota-surface/203283).
- **Kimi:** Kimi Code CLI's local `/api/v1/oauth/usage` and `/api/v1/oauth/userinfo`
  endpoints, available in Kimi Code 2.10.1. The CLI starts with an ephemeral
  bearer on loopback for the duration of the refresh and manages its own OAuth
  credential. Ribbon Field shows the windows Kimi returns, including the
  five-hour and monthly allowances, and drops the cached reading when the
  local account configuration or credential file changes. Reading either
  endpoint does not start a model turn.
- **Muse:** `muse usage --json` (Muse Code 1.4.28 or later; no model turn). Its
  `allowance` is MSP's `SubscriptionUsage`: `window` (shown as Current) and
  `weekly` blocks with `usedPercent`, which may exceed 100, and `resetsAtMs`, plus
  the plan `tier`. Between a window reset and the first turn of the new window
  Muse reports `server_sent_no_usage`; RF then keeps the unexpired windows it
  last observed, or reports that no usage is recorded yet. The last observed
  windows are also saved beside the coordination database
  (`.<database>.provider-limits/muse_windows.json`) so they survive a runtime
  restart. A window past its reset time is never served, a malformed record is
  ignored and counted in `failures.json` in the same directory, and the record
  is removed when Muse reports a signed-out, API-key or no-allowance connection. `api_key`
  connections have no subscription quota; a signed-out CLI requires `muse login`.

CLI collectors run without a browser opener, so a signed-out provider reports
sign-in instead of opening a login page. Claude and Antigravity reads use
private provider endpoints and can change.
Responses are bounded, requests time out, redirects are refused, and raw errors
and credentials never appear in usage responses or logs. This feature does not
buy credits, redeem resets, change provider accounts, or start model turns.

## Runtime commands during a turn

A runtime command that changes the conversation cannot run inside a turn:
`/compact [instructions]`, and `/model`, `/effort`, `/permissions`, `/yolo`,
`/cd`, `/fast` and `/ultrafast` with a change. Submitted while a turn or a
compaction runs, by Enter or Tab and for every provider, it joins the queued
messages ("Queued for after this turn"), where Remove cancels it. It never
reaches the model as steering text. When the turn ends, the queue runs it before
later queued messages and inbox wakes: `/compact` starts native compaction, and
those messages wait until it finishes. A command that could never run is
rejected before it is queued: images with `/compact`, Codex focus instructions,
a runtime known not to offer `/compact`, or an unavailable model, effort or
directory. Reports (`/help`, and `/model`, `/cd` or `/fast status` without a
change) answer at once. Automatic compaction is skipped when the next queued
input is the user's own `/compact`.

## Antigravity automatic compaction

agy has no automatic compaction setting, and each turn re-reads the whole
context from the 5-hour Gemini quota. After an ordinary Antigravity turn
completes with the last reported context at or above the threshold (750,000
tokens by default), RF runs the native `/compact` before any queued work.

The user sets the threshold, or turns automatic compaction off, under
Settings > Antigravity. The value is stored in the coordination database
(`antigravity_compaction_settings`), so the Mac app, browsers and paired phones
share it, and the provider reads it at each check: a saved change applies to the
next completed turn without restarting the runtime. The field accepts 100,000 to
1,048,576 tokens. `GET /api/browser/antigravity/compaction` returns the setting
(also included as `antigravityCompaction` in `/api/browser/config`); `POST` with
`enabled`, `threshold_tokens` (a number, `0` to turn compaction off, or `null`
for the default), or both changes it. Turning compaction off keeps the chosen
threshold for when it is turned back on.

An explicitly set `AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS` in the runtime
environment overrides the saved setting (`0` disables compaction); Settings
then shows the overriding value read-only. Compaction is skipped when the
runtime does not advertise `/compact`, the thread is archived, a review is
active, or a close is queued.

While it runs, composer messages are queued instead of steering, and queued
messages and inbox wakes wait; they then run on the compacted context. A failed
compaction does not pause the queue. One attempt is made per ordinary turn. If an
attempt fails or leaves the context above the threshold, the next attempt waits
until the context grows by another quarter of the threshold.

## Muse compaction

Muse Code 1.4.28 serves native `session/compact` (`/compact [instructions]`).
RF records the capability with each established Muse session, from the host's
`serverInfo.version` or a refused `session/compact`. A cold thread, or one whose
host survived a backend update, therefore offers `/compact` before a host
starts; a session saved by an earlier RF version uses the installed
`muse --version`. `/compact` starts the host and resumes the session when none
is running.

Muse's own automatic compaction waits until its 1,007,997-token window is
nearly full. After an ordinary Muse turn completes with the last reported context
(`session/contextUsage`) at or above 400,000 tokens, RF runs native compaction
before any queued work. Set `AGENT_COORD_MUSE_AUTO_COMPACT_TOKENS` in the runtime
environment to change the threshold; `0` disables it. Compaction is skipped
when the session does not support it, the thread is archived, a review is active,
a close is queued, a native background workflow is still running, or a Muse
request awaits an answer. After a restart, the last saved context reading is used.

Muse compaction is a command, not a turn: it ends with a `compaction` item whose
`outcome` is `compacted`, `noop`, `failed`, or `cancelled`. A manual or automatic
compaction marks the thread busy until that item arrives, a `noop` reply, a host
disconnect, or 15 minutes pass. Meanwhile, composer messages are queued instead of steering,
and queued messages and inbox wakes wait; they then run on the compacted context.
A failed compaction neither pauses the queue nor notifies. One automatic attempt is
made per ordinary turn. If an attempt fails, is rejected, or leaves the context
(`tokensAfter`) above the threshold, the next attempt waits until the context
grows by another quarter of the threshold.

## Refresh and cache

`GET /api/browser/provider-usage` reads the in-memory snapshot without network
activity. `POST /api/browser/provider-usage/refresh` with `{"provider":"codex"}`
refreshes one provider and requires the usual authenticated CSRF token. The page
refreshes every two minutes while visible. Concurrent tabs share one cache and
provider locks. Manual refresh respects the same minimum interval; errors back
off and rate-limit responses honor bounded `Retry-After` seconds.

Transient failures retain the last successful reading, visibly marked as old.
Sign-out, unsupported connections, and changed credential identities clear old
readings to avoid presenting another account's usage. Cached snapshots and
access tokens are process-local and disappear when the app backend restarts.
Agent command receipts persist their returned quota snapshot in the local request
journal, without the account identity; their timestamps describe the original
reading and must not be interpreted as a fresh query later.

## References and validation

Headroom's provider dossiers and connector shapes informed this implementation;
its TypeScript runtime is not a dependency. Reference revision:
[`7d514f6`](https://github.com/amitray007/headroom/tree/7d514f6ba44ef110e080183234b861e06fc5d86a).
The RF implementation and synthetic tests were written independently.

- [Claude research](https://github.com/amitray007/headroom/blob/7d514f6ba44ef110e080183234b861e06fc5d86a/docs/providers/claude.md)
- [Antigravity research](https://github.com/amitray007/headroom/blob/7d514f6ba44ef110e080183234b861e06fc5d86a/docs/providers/antigravity.md)
- [Codex app-server](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt)

Focused tests cover normalization, absent and malformed values, independent quota
pools, refresh coalescing, stale readings, credential changes, fixed error
messages, redirect refusal, HTTP authentication, and page navigation/countdowns.
