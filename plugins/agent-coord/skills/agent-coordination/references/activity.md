# Retrospective activity

Use this evidence when the user asks where their day went, what they worked on,
or how to improve assignments and coordination. Ordinary workers do not need to
load it routinely. Activity observes interactions in Ribbon Field; it does not
measure mental attention or productivity.

## Read the evidence

The Activity dashboard, `query_activity` MCP tool, and CLI share one query:

```bash
agent-coord activity query --start 1793145600 --end 1793232000 --group-by project
agent-coord activity query --start 1793145600 --end 1793232000 --domain web
agent-coord activity history --thread-id THREAD_ID
agent-coord activity settings
```

Times are Unix seconds, with an inclusive start and exclusive end. Compute local
calendar boundaries using the user's timezone, including daylight-saving changes.
Omitting times selects the last 24 hours. Group by `project`, `domain`, `group`,
or `thread`; filter by project path, domain, group ID, or thread ID. Grouping uses
current organization; each raw event also preserves its organization snapshot.
Use `--workspace` (or the tool's `workspace` field) to preserve a workspace-limited
dashboard's boundary, including linked worktrees. Generated review prompts carry it.

Follow `next_cursor` with the same filters until it is null. Totals cover the
whole selected range, independently of raw-event page size. Changed organization
or cleared history may invalidate a cursor; restart the query in that case.

Use `read_activity_history` or `activity history` to page saved conversation
prose and durable dispatcher, review, queue, and coordination records without
activating its provider. Each record identifies its source; delivered input can
appear in multiple sources, so use activity events for counts. Large messages span chunks identified by
`text_offset` and `text_complete`; preserve all chunks. Checkpoints and artifact
links accompany the history. `coverage` states whether saved history is present
or partial. Provider `user` roles alone do not establish human origin. Messages
with unknown timestamps are returned as context, not proof of activity in the
selected period.

## Interpret carefully

Start with raw events and compare plausible explanations. A return without a
message may mean reading a useful answer, checking status, or interrupted work.
Many small requests may be coherent independent work or symptoms of a broader
problem. Inspect the relevant conversations and linked changes before suggesting
a dispatcher, an audit, or a different assignment boundary.

- `message_submitted` records an accepted human app input once, including queue
  acceptance. Later queue delivery, inbox wakes, and inter-agent assignments do
  not add human messages.
- `visit_started` / `visit_ended` are observed foreground visits. Automatic restore
  and programmatic selection are separate from human navigation and focus.
  Navigation visits recorded after this field was added carry `details.surface`:
  where the selection began, such as `sidebar`, `cards`, `working-set` (Focus),
  `atlas`, `search`, `tabs`, `panes`, `conversation`, `notification` (web
  notification click), `shortcut`, or `other`. Native app notification clicks
  and app links still arrive as programmatic selections without a surface.
- `decision_submitted` records explicit app decisions such as an approval, stop,
  or command. `organization_changed` retains organization edits.
- `thread_state_changed` records each change to a thread's `attention`, `pinned`
  or `quiet` state, with `details.changes` holding the before and after values.
  The actor is `human` for app, paired-device, terminal and person-run CLI
  changes, `agent` for an agent session's CLI command, app-agent request or
  external work (`details.requester_session_id` names the session when known),
  and `system` for automatic transitions. `details.reason` explains automatic and
  side-effect changes: `snooze_due`, `message_accepted`, `quiet_message`,
  `created_quiet` or `external_work_quiet`.
- Counts use human-origin observations. Missing visit ends remain incomplete;
  they are not silently converted into attention duration.

## Client device

A human event recorded through the interface names the form factor the person
acted from, in two enumerated fields stored in `details_json` as
`details.device_class` and `details.display_mode`:

- `device_class`: `mac_app` (the Ribbon Field macOS app), `mac_browser`, `ipad`,
  `iphone`, or `other`.
- `display_mode`: `native` (the macOS app), `pwa` (installed to a home screen or
  dock), or `browser` (a browser tab).

The interface classifies itself, because iPadOS reports a Macintosh User-Agent;
it sends the two words in the `X-Ribbon-Device-Class` and `X-Ribbon-Display-Mode`
request headers. The backend stores a value only when it is in the enumeration,
and never stores a User-Agent string, screen size, or other identifying detail.
The fields appear on `visit_started`, `visit_ended`, `message_submitted`,
`decision_submitted`, `organization_changed`, and human `thread_state_changed`
events made from the interface. They are absent on events recorded before
Ribbon Field 0.1.117, on agent and system-attributed events without a browser
request, and on changes made from a terminal or the CLI.

`activity query` projects both fields onto every event as top-level
`device_class` and `display_mode` (null when absent), and returns `clients`: one
row per device and display mode seen in human events over the whole selected
range, latest first, with `events`, `last_occurred_at`, `last_kind`,
`last_thread_id`, and `last_event_id`. `clients[0]` therefore names the device
of the most recent human activity in the range without paging raw events.
`activity history` adds `device_class` and `display_mode` to a saved `user`
message when the recorded human inputs of its turn agree on one device.
A device names where an interaction happened; it does not establish that the
person is still at that device.
- Coverage includes recording start, pauses, and clearing. Existing work threads
  are not backfilled into invented historical visits.

Report observations separately from interpretations. Cite event IDs, threads,
turns/messages, and artifacts so the user can inspect the basis. Prefer a few
concrete experiments or assignment briefs over a productivity score. Do not
reorganize work, modify code, or launch additional agents merely because an
activity review suggests doing so.

## Agent execution history

`turn_started` and `turn_ended` record accepted lifecycle transitions for app
providers through the shared runtime, and for terminal sessions through their
start/stop hooks. Both have `actor: "agent"`, `source: "turn_lifecycle"`, and the
usual `thread_id`, `occurred_at`, `received_at`, `sequence`, and organization
`snapshot` (client, project, group, creator and fork lineage). `occurred_at` is
captured at provider-event receipt and survives deferred database persistence;
`received_at` is when the ledger write is accepted. They do not add to
human totals or groups. HTTP activity queries default to `include_turns=false`,
so the Activity dashboard retains its existing requests, interaction rows, empty
state, and pagination, including with an older interface during runtime updates.
HTTP consumers opt in with `include_turns=true`. CLI, MCP, and Python queries
include turn events by default; CLI `--include-turns false` or the Python/MCP
`include_turns: false` field excludes them before pagination.

Pair events by `(thread_id, turn_id)`. A native turn ID is used when available;
otherwise a durable generated key identifies a terminal turn, with
`details.native_turn_id: null`. Duplicate native callbacks and repeated
completions create one event per transition. Recording is best-effort within a
savepoint: recorder exceptions discard only telemetry writes and are logged;
turn starts and completion state still commit. A recording error therefore
represents missing evidence, not evidence that lifecycle processing failed.
Each event includes:

- `details.started_at`: Unix seconds for the recorded turn start. The end event
  repeats it so a consumer can recover a start outside the queried period.
- `details.native_turn_id`: the provider ID, or null for hooks without one.
- `details.trigger`: `human`, `inbox`, `schedule`, `agent`, or `unknown`.
  App direct inputs (including queued human follow-ups) are human; automatic
  coordination/dispatch wakes are inbox. Inter-agent assignments therefore
  appear as inbox starts. Scheduled turns are identified by their exact saved
  schedule turn ID. Explicit agent origins can be recorded as agent. Terminal
  hooks and older providers without origin evidence remain unknown; thread
  ancestry and prompt text do not establish a trigger.
- `details.origin`, when available: the runtime notification origin (`user`,
  `coordination`, `dispatch`, `schedule`, or `agent`). This is separate from the
  trigger; scheduled prompts can have a notification origin of user.
- End events additionally have `details.status`: `completed`, `failed`, or
  `interrupted`. A human steering an existing turn does not change its start
  trigger. A confirmed provider disconnect follows the runtime's existing failed
  or interrupted completion path. Terminal stop hooks report completed when no
  authoritative provider outcome is available.

To reconstruct running agents, replay starts and ends into a set keyed by
`(thread_id, turn_id)`; count distinct thread IDs in the set. Query from before the
period of interest (or retain an earlier baseline), since a start before the
range with no end inside it will not appear in that range. Ranges are half-open;
a start at a boundary is included and an end at that boundary belongs to the next
range. Drain every page and deduplicate by event ID when polling overlapping
ranges. Existing cursors freeze the cutoff, so start a new query for new events.

Recording pauses and clearing apply to turn events too. No execution history is
backfilled, and running turns at activation may lack a start event. A missing end
can mean a still-running turn or missing evidence after a crash, pause, or
upgrade; do not treat it as proof of indefinite execution. Existing coverage
metadata describes ledger availability, not guaranteed lifecycle completeness.
Current execution state may help reconcile the present, but cannot prove a past
end time. Activation of app lifecycle recording requires a backend runtime
handover to a new payload; plugin refresh alone only updates CLI/hook consumers.

## Local controls and review launch

The dashboard supports pausing recording and clearing local activity. Clearing
activity does not delete conversations. Telemetry stays in the local coordination
database; launching a review gives the selected agent access to evidence through
the same tools and CLI. Evidence it reads becomes context for that agent's
configured provider. There is no separate analytics service.

Review creation uses a stable request ID and a fixed period cutoff. A transport
retry returns the same review. An uncertain startup preserves any created thread
and asks the user to inspect it instead of automatically creating another agent.
