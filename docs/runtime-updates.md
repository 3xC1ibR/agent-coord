# Updates that preserve running work

Ribbon Field updates must preserve active agent work whenever the new desktop
interface is compatible with the running runtime. This removes a barrier to
receiving fixes and continuing to use the installed app.

This document records the implementation contract and rollout procedures.
On November 22, 2026, update `0cebf86a` replaced build 60 with version `0.1.11`,
build `62`, while sampled Codex and Claude work continued. A read-only audit and
independent spot check verified unchanged provider processes, native execution,
long tools, retained approvals and submission identity. This is observed live
continuity, separate from the interrupted build 52 adoption and build 54 reboot
recovery. See the [live evidence](#observed-following-upgrade) and the
[earlier incident and acceptance gaps](runtime-upgrade-incident-2026-11-22.md).

The failed-launch follow-up, commit `9177309`, was published as version `0.1.14`,
build `65`, after exact-source CI, signed artifact validation and full-size
readiness checks. The laptop remained on build 63 when checked at 01:19 UTC on
November 23; a later operator instruction holds further local deployment.
Publication therefore does not establish local build 65 activation. See the
[failed-launch rollout record](#failed-launch-recovery-and-published-correction).

This installation already has an independent runtime. Future authorized local
changes use the [normal local rebuild workflow](../desktop/macos/README.md#build-and-install-locally),
not the legacy one-time interruption below. Public publication remains a
separate outcome; an installed app or a passing CI run alone does not establish
published customer updates.

## Keeping local conversations available during a full-database upgrade

The macOS interface can stage an interaction gateway from the retained signed
candidate while the original coordinator still serves. Its loopback origin stays
stable while the old supervisor closes its listeners and copies the rollback
database. The original coordinator remains the sole owner of provider processes,
approvals, scheduling and the live database. The gateway reads committed
conversation snapshots and identifies them as saved. During the handover, search
reports its bounded coverage. An action that requires the coordinator returns
an explicit refusal if the coordinator cannot receive it.

An explicit backend update binds the original coordinator instance, candidate
payload and update request ID. While the interface is attached to an older coordinator, the gateway acknowledges
eligible ordinary messages after committing the original request and expected turn
to its private intake. It forwards staged messages to the original owner one at
a time. Preparation stops new legacy deliveries and waits for already dispatched
work to reach a canonical outcome. The listener remains available throughout
this wait. After the switch, independent conversations drain concurrently in
receipt order within each conversation. The normal
provider receipt on the authenticated receiving coordinator determines delivery.
The gateway can reissue the same ordinary transfer only to a receiver that
reserves the same request before any provider operation. An ambiguous native
outcome stays visible for reconciliation. Rollback to an older receiver permits
a single delivery attempt. Stop Work and Quit and pending approvals retain their
existing authority.

Use the retained candidate helper with `--runtime-interaction-continuity` for both
staging and activation. The native interface selects that path automatically.
Compare the independent interaction URL and the serving coordinator URL, then
verify both on the exact signed candidate under continuous opens, sends and
streaming. A successful backup or a successful standalone candidate run leaves
the upgrade test outstanding. Inspect `interaction_settled` and the committed
payload before returning the interface to the coordinator. Retire the settled
listener through its authenticated control and retain its original receipts.

## Inbox recovery after a runtime exit

A cold app conversation can retain an unfinished native turn after its runtime
exits. Inbox polling permits provider reconciliation when execution evidence
matches that exact turn and the recorded runtime has closed or its process no
longer exists. An expired heartbeat alone is insufficient. Reconciliation runs
before the stale active flag can block the conversation, without clearing that
flag or submitting work on the strength of process evidence alone.

Native completion restores normal inbox eligibility. A native interruption or
failure is recorded and retains the normal explicit recovery requirement; a
native active turn remains busy. Stop, uncertain submissions, queued user input,
pending Close and live runtime ownership continue to take precedence. The final
claim and submission checks still require an inactive turn.

November 8 validation passed all 51 wake tests, 1,176 JavaScript tests and the
isolated native quit/reconnect smoke check. The complete Python 3.12 run executed
2,353 tests with 16 skips and one unrelated batching-budget assertion failure
that reproduced identically on unchanged `4cb1832`: SQLite 3.51.0 uses the exact
ordinary-row fallback, while that test expects native JSON batching. The matched
15-second database admission gate passed with zero errors/timeouts, 250.516
receipts/s, foreground p95 0.976 ms and writer-hold p95 0.387 ms. Independent wake
review found no confirmed blocker.

## Legacy backend restart and first-adoption recovery

Native available-update alerts offer **Install** and **Skip for Now**. Local
desktop attachment requests `--runtime-confirm-updates`; runtimes advertising
`runtime_update_prompts: 1` hold that exact pending payload without closing work
admissions or performing an idle handover. Status reports `pending_confirmation`.
Reattaching the same payload cannot clear the hold; selecting the current payload
cancels it. An explicit guarded update or an existing signed installation
authorization permits activation. Older runtimes retain their original first
handover behavior and are not shown a skip choice they cannot enforce.

The native interface offers each pending payload once per launch while active.
Skip retains the update in the menu, and a newer payload is eligible for a new
prompt. Install rechecks the payload identity after the dialog, preserving the
existing activation, rollback and recovery checks. Signed release prompts use
Sparkle's temporary dismiss choice, rather than permanently skipping a version.

Legacy runtimes advertising `runtime_updates: 1` support an explicit **Apply Backend
Update… → Update and Continue** operation. A staged local build exposes it in the
existing update menu, including builds without Sparkle. Signed installation
authorization is bound to the live source instance and target release; attachment
of the matching installed bundle requests the same operation. Passive attachment
continues to use the existing idle handover. An already running older backend
must reach its original idle boundary once to acquire this capability.

During a supervised handover the source keeps accepting work while it validates
the candidate and the candidate interpreter preloads its modules. The source
then closes admission, drains accepted operations, flushes provider bookkeeping
and freezes its projection. It takes the SQLite rollback snapshot and saves the
schema metadata at that boundary. Only then can the candidate open the live
database, run migrations and load the frozen projection. A preload failure
leaves the source serving. A failed database trial restores the quiescent
snapshot and previous schema before the source resumes.

The paused candidate reports readiness. The supervisor persists its commit
before releasing the candidate to admit work. A missing activation receipt
after commit restarts the target on the live database. Stop Work and Quit
during a database trial restores the previous payload and stops. Stop after commit
retains the target's schema and acknowledged writes, retires both coordinators
and stops the transport. A subsequent explicit launch uses the committed target.

An existing installation retains its supervisor across coordinator handovers.
A supervisor without the `candidate_preload` capability starts the candidate
cold inside the admission pause. In a three-upgrade fixture run without preload,
cutover took 446–565 ms and send p99 was 572 ms. Preload becomes available
after a full runtime restart with a supporting supervisor and candidate. A
normal interface quit keeps the supervisor running. These measurements use
fixture databases. Production migration time and the SQLite backup fallback
also contribute to the pause.

The three-upgrade fixture in `tests/test_runtime_edge.py` fails on any failed
request, on an event stream reset, and on any cutover that outlasts the edge
hold. Its latency budgets apply to the fastest of the three cutovers: 250 ms
for the pause and 200 ms for a send held by it (300 ms in hosted CI).
Scheduling and disk delay on a shared host only add to a cutover, whereas a
slower handover slows all three. In 37 hosted reports from 2026-12-11 to
2026-12-13, each failure of the earlier rule, which held every cutover to the
budgets, was a single slow cutover among three with no failed request. The
fixture flushes the copied candidate before each activation, and it does not
evaluate the budgets when the host's load average exceeded its processor count
before the test began. The report named by `RIBBON_BENCH_REPORT` records every
cutover, the update phases, the held sends and the host load.

Recovery is a new turn in the saved native conversation, not uninterrupted
execution. Before submitting it, check the exact source turn, native history,
settings, completion, Stop, approvals, queued user input, and uncertain delivery
receipts. Codex uses native turn history; Claude also verifies its native transcript
and source input UUID, conservatively excluding ambiguous completion. Kimi,
Antigravity and Muse currently require explicit continuation because their
history adapters cannot establish native execution state. A stable receipt and
durable submission claim prevent automatic replay after uncertain acceptance.
No recovery prompt replaces the original assignment. The prompt requires checking
external action outcomes before repeating them. Automatic workers remain paused
until the recovery decisions finish.

Stop cancels the transaction and recovery using an independent durable
cancellation record. Status polling cannot undo Stop. If shutdown misses its
deadline, the supervisor may terminate its verified parent runtime process group;
provider processes in separate groups may remain alive. Such an update keeps
**all admissions paused**, across commit, rollback and later bootstrap, and marks
continuations uncertain. Inspect native execution and external tools before an
explicit maintenance `resume`. Do not mistake backend activation for completed
cleanup or resume uncertain actions blindly.

The old runtime proves a clean stop only after its bookkeeping drain saves every
required write. The drain has no sequence barrier: completion and disconnect
events that stopping providers emit while it drains belong to the same shutdown.
Drain writes use foreground writer admission with a one-second wait, instead of
the 100 ms background admission that starves behind sustained foreground writers.
The drain shares one 20-second monotonic budget with provider shutdown, leaving
the remainder of the supervisor's 30-second deadline to stop the worker, finalize
recovery and write the exit proof. Optional derived work keeps its rotation slot
but cannot extend the drain. An unsaved search seed or backfill step is rebuilt
later and does not make the stop unclean. Unsaved required writes still withhold
the proof, so the supervisor keeps the update paused for review.

Each update records `update.shutdown`, a content-free drain measurement. It
includes clean status, drain and stop seconds, the remaining deadline, the
initial backlog and submissions while closing, required writes and up to ten keys,
the oldest required age, unsaved optional writes, failed keys, the in-flight key,
retries, and worker exit. It also records writer state at the moment before stop:
active operation and duration, queue depth, admission timeouts, and recent
timeout and slow-scope records. An unclean drain also logs that report.

While a committed update awaits review, rejected HTTP, CLI, hook and MCP requests
return that state instead of "Try again shortly": waiting will not resume work.
Coordination requests report `RuntimeRequestUnavailable`. The hold and its status
explanation survive restart and reattachment until an explicit resume.

After inspecting tool outcomes, authenticated maintenance `resume` records the
review decision durably and clears the runtime's pause warning before reopening
admissions. A later restart preserves that decision. Uncertain conversation
recovery records remain uncertain and are never automatically replayed by resume
or restart; continue those conversations only after their outcomes are known.

Authenticated status includes `update.id`, `phase`, exact `target`, `error`,
`requires_review` and `recovery` counts plus each conversation's state/reason.
The terminal outcomes are `committed`, `rolled-back`, and `failed`. Verify the
serving payload equals the committed target; the UI retains the update operation
until that check succeeds. The supervisor records `committed` before the candidate
serves, so for the rest of the cutover the health endpoint reports status `updating`
with the previous payload beside a `committed` update. That reply is an update in
progress: compare the payload with the target only once the status is `serving`.
SQLite rollback covers coordination state, not external
filesystem changes or tool side effects. Retained payloads and rollback files are
private runtime state and must not be removed during an update.

Source validation uses isolated process tests for successful continuation,
approval exclusion, queued input, cancellation during candidate migration,
SQLite/schema rollback, and Stop followed by status polling. The November 22
integration evidence below supersedes the earlier source checks for its exact
revision; the October 28 evidence applies to the earlier idle handover.

November 4 source validation ran 2,231 regression tests with 20 platform/optional
skips. The only failure was a desktop isolation fixture that also failed on
unchanged baseline `809e6b3`: it started two independent servers on one database.
The fixture now uses separate databases; its 14-test file then passed with five
macOS-only skips. The full suite was not repeated after that fixture-only repair.
All 46 update lifecycle, recovery and transaction tests passed in the full run.
Caller identity was cleared for the test process as documented in `AGENTS.md`.

The required database gate passed on backend source fingerprint
`386eecf37d2dab429f8ef04867c77a0f44342fc21c1a7cf3d99c28656b05fa9e`:
15 seconds, six foreground writers, one background writer, two readers and 128 KiB
chunks, with the regression suite also running. It produced 3,719 durable receipts
in 15.011 seconds (**247.752 receipts/s**), **zero errors**, **zero admission
timeouts**, foreground **p95 9.692 ms**, and writer-hold **p95 4.807 ms**.
No running installation, plugin cache, or signed release was replaced by this
source validation.

## Background tasks inside Claude Code processes

An agent can end its turn while a background command or subagent still runs inside
its Claude Code process, which wakes the agent when the task ends. The task ends
with the process, so two rules apply:

- A process with live background tasks is busy. Idle release keeps it, and
  `busy_reasons` reports `Claude background tasks`. A coordinator replacement
  retains the process in the provider transport, so these tasks do not defer a
  compatible update. A command that never exits, such as a development server,
  keeps its process until the conversation is closed or the command stops.
- A process that ends with live background tasks is reported. Claude Code sends
  the complete live set whenever it changes; `claude_background_work` holds it per
  transport channel and commits with the event cursor. The residency sweep, every
  60 seconds, turns each row whose process has ended into one `background_work_lost`
  message to the conversation, which names every task. The row's removal and the
  message share a transaction. The cause does not matter: a changed setting, a
  crash, a signal and a restart take the same path.

Nothing is restarted, and the user is not notified. The message follows the
ordinary inbox rules, so a user Stop holds it until the user's next instruction.
Closing the conversation and **Stop Work and Quit** discard the record.

A process attached from a version without this record is kept until it reports its
live set or is replaced, because the coordinator cannot tell what it runs.

On December 24, 2026, two conversations lost work this way. Both processes were
closed by the idle release sweep and not by a backend update. Thread `79279d3d`
lost a background command at 01:24:31 CT, 61 seconds after its turn ended; the
0.1.150 backend began serving about two minutes later. Thread `a370f26b` lost three
subagents at 03:46:04 CT, during a coordinator run that lasted from 01:27 to 04:56 CT.
The transport holds a completed `close` command for both processes. The regression
tests are in `tests/test_claude_background_work.py`.

## Uninterrupted coordinator upgrades

The integrated backend implements stable provider ownership for Codex and Claude.
A provider-neutral transport process retains their processes, pipes, native turns,
long-running tools and pending approvals while the coordinator and provider
adapters are replaced. Status advertises `uninterrupted_updates: 1` and identifies
both the active coordinator payload and the retained transport. The transport
owner itself, provider executables and machine restarts are outside this contract.

Compatible replacements close admissions, drain accepted operations, freeze the
versioned projection and start the candidate against the same transport. Commands
carry durable content-bound receipts; projection effects and the event cursor
commit together. Failed candidates restore the prior coordinator and database
snapshot without resubmitting native turns. Uncertain deliveries remain uncertain.
Explicit Stop still ends work and verifies transport shutdown.

An explicitly requested replacement closes new admissions before waiting for
accepted requests to drain. Continuous interface polling and agent requests cannot
starve that boundary. The drain has a 30-second monotonic deadline measured from
admission closure; a timeout fails the update and reopens the current backend.
Status exposes the `draining` phase, current `blocked` reasons and
`admission_drain_seconds`. Kimi, Antigravity and Muse work follows the bounded
procedure in [Explicit updates with coordinator-owned providers](#explicit-updates-with-coordinator-owned-providers);
work that becomes unsupported during a drain reopens admission so it remains
answerable. Passive updates continue to wait for a quiet request boundary.

A standby coordinator continues the change token (`X-Agent-Coord-Token`) of the
coordinator it replaces, read from the owner-only `edge-route.json`. Pages that
reach the coordinator without the loopback edge, such as a paired phone on the
private Tailscale route, therefore make their next change without reloading. A
cold runtime start issues a new token. A page refused for a stale token reads the
current one from its own origin and repeats the refused change once; the refusal
precedes any work, and only a same-origin page can read the token.

Coordinator startup migrates only incomplete work-thread metadata, including
missing request text, directories and current Beads links. Restoring the adapter
projection preserves loaded providers and active turns without reading every
conversation history before readiness. The existing history read and event paths
load saved transcripts when needed. Restored dirty flags are cleared because
the history and projection cursor were committed together; a failed subsequent
event still rolls back its history changes and cursor as one transaction.

Native update confirmation remains effective: a held pending payload does not
activate until Install or **Apply Backend Update… → Update and Continue** authorizes
it. Passive compatible attachment without a confirmation hold can also replace the
coordinator while supported turns run. Active Kimi, Antigravity or Muse turns and
Muse background workflows defer a passive replacement; an explicit update pauses
and continues eligible turns as described below. Incompatible transport or
projection versions also defer activation; they do not fall back to interrupting
agents. Providers keep executing while the interface reconnects, so bounded HTTP
or event-stream gaps are possible.

### Explicit updates with coordinator-owned providers

The coordinator owns the Kimi, Antigravity and Muse processes, so the provider
transport cannot retain them across a replacement. On November 23, 2026, an
installed build 64 stayed `accepted` indefinitely behind such turns while the
interface showed only "Updating backend…". Runtimes that advertise
`interrupted_provider_continuation: 1` bound that wait for an explicit Install
or **Update and Continue**. Passive updates never interrupt work.

1. Admission stays open for up to `UPDATE_UNSUPPORTED_GRACE_SECONDS` (30) while
   those turns may finish on their own. `update.notice` names the conversations.
2. A pending approval or question on such a turn, or a running Muse workflow
   (background or inside the foreground turn), keeps the update waiting with
   admission open. The notice names the conversation. Approvals are never
   withdrawn, and no native evidence shows that resuming a Muse session
   restores a workflow.
3. The candidate is probed and its rollback space checked before any provider
   is signalled. Then admission closes and accepted operations drain.
4. Each exact turn is recorded in `runtime_update_interruptions` and in
   `runtime_update_recoveries` as `interrupting`. Immediately before signalling,
   the update rechecks the active turn and its approvals. It then sends the
   adapter's native interrupt, marked as update-owned: this is neither a user
   Stop nor a failure report. Each adapter refuses that interrupt under its own
   lock while a request is pending. After it begins stopping, it declines a
   late provider request to the provider instead of presenting it, so no
   approval shown to the user is withdrawn. No turn is signalled after
   `UPDATE_INTERRUPTION_SECONDS` (20). Each signalled turn must reach a saved
   terminal state within `UPDATE_CONFIRMATION_SECONDS` (10) of its interrupt
   returning.
5. Outcomes: `confirmed` turns become `prepared` for one continuation. A turn
   that finished on its own records `finished` and keeps its outcome, including
   the failure guard of a natural failure. A turn with a pending approval, or
   one reached after the signalling budget, is `withdrawn` and keeps running.
   A recorded user Stop is carried out with its user origin and never
   continued. A turn that is still running, or that stopped without a saved
   outcome, is `unconfirmed`. The latter keeps the failure guard.
6. If any turn still blocks transfer, or any outcome is `unconfirmed`, the
   update fails visibly. The current coordinator then immediately continues
   the turns it paused. The same applies if admission reopens and new
   provider work starts before the handover; no second round of stops runs.
   Otherwise the ordinary uninterrupted Codex and Claude replacement proceeds.
7. After commit, after rollback to the previous coordinator, or after a failure
   before handover, the serving coordinator submits one continuation into the
   same native session (`session/resume`, `session/load` or Muse
   `session/resume`). The existing recovery guards apply: queued user input
   first, user Stop, settings changes, closure, approvals, uncertain receipts,
   and claims `prepared → submitting → continued | uncertain`.
8. A coordinator that exits during step 4 leaves those rows `uncertain`, and
   they are never continued automatically. A restarted coordinator marks an
   update failed if its accepting coordinator exited before handover. This
   includes a `stopping` update when the previous payload restarts, and it
   applies to Codex and Claude updates as well, which previously stayed stuck
   in that phase. Confirmed turns then continue once. Stop Work and Quit
   cancels continuation.

`continued` means the provider accepted the continuation, not that it is
running successfully. `recovery.conversations[].continuation.status` reports the
native result (`running`, `completed`, `failed`, `interrupted` or `superseded`).
A failed continuation, such as one hitting a provider quota, keeps its ordinary
failure report and inbox guard.

The behavior runs in the outgoing coordinator. A running build without it,
such as build 64, cannot acquire it retroactively, so the first update from
such a build still waits while these turns run. Its native prompt now says so.
Both prompt variants depend on capabilities the running runtime advertises.

Inspect an update without private files or HTTP routes:

```bash
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-command update-status
```

It returns `update` with `phase`, `notice`, `blocked`, `unsupported`, and
`recovery` counts and conversations, including each `interruption` and
`continuation`. It is read-only: it never bootstraps a runtime. Without a live
owner it returns the saved transaction as `unavailable`. It reports state; it
does not replace explicit recovery controls such as `thread resume`.

Regression evidence for this path is `tests/test_runtime_unsupported_update.py`.
Its in-process tests drive the real Kimi, Antigravity and Muse adapters and
stdio connections against the independent wire fixture
`tests/fixtures/update_interruption_provider.py`. Its process test covers the
actual runtime, provider transport and supervisor with that fixture as `kimi`.
On unchanged `2d7e525`, 16 of the original 18 in-process tests and the process
test fail. The process test leaves the update `accepted`. The two that pass
there are invariants: passive updates never interrupt, and every adapter
reports a finished turn with the phrase the update recognizes. Nine further
tests cover findings from an independent review: slow interrupts beyond the
signalling budget, an interrupt that does not stop its turn, approvals that
arrive before or inside the adapter interrupt, Muse foreground workflows, a
second round of work, a crash after `stopping`, and Antigravity Stop origin.

The full ownership, receipt, retention, crash-recovery and rollback contract is in
[Provider ownership during coordinator replacement](runtime-provider-ownership.md).
The unchanged [`runtime_live_acceptance.py`](../scripts/runtime_live_acceptance.py)
gate and additive [`runtime_upgrade_validation.py`](../scripts/runtime_upgrade_validation.py)
exercise the real backend in private runtime directories using wire-level fixture
providers. The additive driver measures interface gaps and sustained commands as
well as provider PIDs, native turns, approvals, tool completion and replay.

### November 22 integration validation

The reintegration onto current main is commit `6d636c9`, tree
`11682d841e5d98f151615c3016f6205c1601fcd1`. Python 3.12.7 ran the complete
regression suite once: **2,633 tests, 26 platform/optional skips, 941.136 seconds**.
A fresh independent Claude review found no blocking finding and accepted guarded
first adoption. The signed build 52 and 53 bundles passed strict signature,
backend-snapshot and native quit/reconnect checks.

The unchanged original gate passed 596 checks across 50 replacements. The
independent driver passed 2,838 checks across steady traffic, idle replacement,
rollback, candidate/coordinator crashes, coordinator termination, Stop during
preparation and transport-owner failure. Its steady workload included another
50 replacements, with activation p95 4.899 seconds and maximum observed event
gap 2.504 seconds. Six wire channels delivered all 3,600 events exactly once at
60 Hz for ten seconds; a blocked writer remained isolated. Six simultaneous
streams with 150 archival turns and 2,634,000 characters per conversation also
passed three replacements.

The original gate recorded 308 HTTP 400 responses and 282 unavailable-owner
responses during replacement. A separate three-replacement diagnostic captured
all 19 HTTP 400 response bodies as maintenance-pausing-new-work responses.
Provider continuity does not imply continuous HTTP availability.

The matched database gate compared baseline `6d3a900` with candidate `6d636c9`:
15 seconds, six foreground writers, one background writer, two readers and
128 KiB chunks. Both passed unchanged budgets with **zero errors and admission
timeouts**.

| Database measurement | Baseline | Candidate |
| --- | ---: | ---: |
| Foreground receipts per second | 251.278 | 252.147 |
| Foreground latency p95 | 1.932 ms | 1.830 ms |
| Writer hold p95 | 0.512 ms | 0.366 ms |

The matched HTTP workload used six streams at 6 Hz, three windows, writes at
3 Hz, 1,500 KiB histories, 30 sends and 15 reads per selected endpoint. Both
passed all existing latency and persistence-health budgets with zero errors.
These finite observations establish budget compliance, not a causal speedup.

Private process proofs using copies of the actual installed build 51 modules
passed 37 checks each for ordinary and SIGTERM-resistant providers: guarded
adoption followed by an uninterrupted replacement, retained provider/tool/native
turn identities and exactly one completion. Source validation and these private
proofs remain distinct from live activation and the following installed-runtime
proof. Local artifacts are under `build/uninterrupted-integration-validation/`,
`build/uninterrupted-integration-review/` and `build/uninterrupted-runtime-activation/`
in the integration worktree.

### Live adoption, incident and reboot recovery

The first guarded adoption from build 51 to build 52 committed at
05:21:25 UTC on November 22, update
`c357c510-c13c-4801-8846-b94419375bc5`, payload `203dd3ff…`. The old
bookkeeping drain did not prove a clean stop. Operator review and authenticated
resume at 05:23:17 reopened admissions, retaining ten uncertain conversations
and two skipped, withdrawn approvals. No continuation was automatically replayed.

Build 52 then encountered a valid Codex command item with
`aggregatedOutput: null`. Applying a later output delta raised `TypeError`,
halting the shared durable projection at cursor 1237. Provider events remained
journaled, but Codex and Claude event delivery and initialization were blocked.
Build 53 was not staged or activated and no following live proof ran.

The machine rebooted at **23:30:42 CST on November 21**
(05:30:42 UTC on November 22), ending every pre-reboot local process.
Recovery also exposed tuple mapping keys and tuple set members decoded as
unhashable lists. Repairs `e84f1ee` and `f6e2b32` corrected these defects;
`8abb218` refreshed the plugin. Build 54, payload
`4d9e106462e24ab369ddc779e1572b7ee81d4623ccc2fdb24690b16910c1a4b9`,
was installed and committed through the supported recovery flow. Its new-boot
transport uses epoch 2. This was cold recovery, not uninterrupted replacement.

The recovery checks passed 127 browser-session tests and 21 projection/recovery
tests, including the exact retained event reproduction and compound hashable
state. The repair database gate on Python fingerprint `cf34428e…` passed its
15-second, six-foreground-writer/one-background-writer/two-reader, 128 KiB
workload: **245.262 receipts/s**, foreground **p95 4.078 ms**, writer-hold
**p95 3.256 ms**, **zero errors and admission timeouts**. This is a separate
budget check, not a matched performance comparison with the earlier runs.

Read-only verification found build 54 serving, unpaused, with no pending update
or transport projection error. The recovery report records explicit new native
turns for all 13 targeted conversations while preserving withdrawn work. These
are resumed assignments, not the original pre-reboot turns. The complete suite
and repeated-upgrade acceptance were not rerun on the repair commits.

Local recovery receipts are under `build/runtime-incident-recovery/` in the main
checkout, including `runtime-verification.json`, `continuation-verification.json`
and `database-performance.json`. The original adoption and failure receipts are
under `build/uninterrupted-runtime-execution/receipts/` in the integration
worktree. The recovery instruction prohibited another activation during that
recovery. Subsequent authorized updates supplied the live continuity evidence
below; the reboot recovery itself remains an interrupted transition.

### Observed following upgrade

Update `0cebf86a-9f25-46dc-bdc5-bdd250982a94` replaced payload `3195983b`
with `2d76d06e` at 16:02–16:03 CST on November 22. The pre-swap rollback
database retained projection cursor 925293. Its transport instance matched the
serving target, and ten open channel/PID pairs remained unchanged under transport
PID 8569. A native Codex turn ran from 15:08:52 to 16:08:01 with one start and
completion and an unchanged submission receipt. Two already-running Codex commands
completed successfully at 16:14:55, and one managed Claude tool retained its
invocation identity from 15:43:09 through its result at 16:10:42. Two complete
pending approval requests were exactly equal before and after replacement.

The audit and independent spot check are Agent Coord messages 34355 and 34356.
Primary local evidence is the runtime's `update.json`, `update-backup.sqlite3`,
the current coordinator projection and native Codex/Claude transcripts. This
proves continuity and no replacement submission for those witnesses, not every
earlier installation or every historical submission. Claude's native evidence
uses session, message and tool-use identities; its adapter turn UUID is separate.
Transport epochs fence coordinator claims and do not count transport restarts.

The audit also identified a separate failed-launch restore defect, tracked as
`agent-coord-mkv8`. A removed working directory left a closed transport channel
with no PID and an uncertain launch receipt. Forty-two recorded restore attempts
failed between 15:57:51 and 16:00:02 CST. A bounded reconciliation removed its
derived channel entry without replay; build 62 resumed service but retained the
warning. This separate defect does not invalidate the observed continuity proof.

### Failed-launch recovery and published correction

The cause repair in `91d258b` distinguishes a provider process rejected before
input from an uncertain delivery. A missing working directory fails cleanly.
For the retained legacy ENOENT receipt, the coordinator inspects the owner's
closed channel with no PID before recording rejection; it never resubmits the
failed open. Uncertain writes and launches without that proof remain uncertain.

A separately authorized build 63 update,
`9fb545c8-0e5b-404a-9b4a-54426e58ac5a`, committed on November 22. Observation
across that replacement recorded 16 unchanged channel/PID pairs, 17 unchanged
active turn identities and four retained approval hashes. Transport PID 8569
continued under epoch 55, the original coordinator receipt became `rejected`,
and the live delivery warning cleared. The owner journal retains its original
receipt as historical evidence. This observation allows bounded HTTP gaps; it
does not establish uninterrupted interface availability.

Follow-up `9177309` removes only the proved-rejected derived channel in the same
transaction as its terminal receipt. Keeping a closed channel with no PID would
prevent an older coordinator from loading it after a downgrade. Malformed
retained receipt JSON now remains uncertain, with its original bytes preserved,
instead of preventing restoration of an otherwise recoverable orphaned receipt.
A fresh independent Claude review passed 40 real old/new-owner checks, including
downgrade, lost acknowledgement, malformed evidence and no replay; the older
source failed seven controls. Local checks passed 30 projection and 11 recovery
tests. The unchanged database gate passed with zero errors or admission timeouts.

[Exact-source CI](https://github.com/3xC1ibR/agent-coord/actions/runs/45082941373)
and the [signed release](https://github.com/3xC1ibR/agent-coord/actions/runs/45082980278)
completed for `9177309`. Both architecture artifact sets were validated and
downloaded through the public host. The immutable
[build 65 manifest](https://downloads.ribbonfield.com/releases/0.1.14/release.json)
records version `0.1.14`, build `65` and that source commit. The signed candidate
reached prepared, paused trial readiness in 5.4876 seconds normally and 4.5827
seconds with an orphaned launch receipt on an 8.46 GB, 1,853-conversation clone,
below the 30-second deadline. Its isolated fixture accepted no provider commands.

Further local staging, installation and activation were subsequently held by
operator instruction. At 01:19 UTC on November 23, build 63 was serving unpaused,
with no pending payload or transport warning. Build 65 had not been staged or
activated, and its planned native long-tool probe had not started. The read-only
version-targeted observer expired after recording only build 63; that timeout is
not evidence of a failed backend update. Local acceptance of build 65 or a
validated successor remains separate from its completed public publication.

Local receipts are under `build/corrected-runtime-release-65/` and
`build/provider-launch-recovery/`. The latter keeps the build 63 observation in
`runtime-observation/` and the unfulfilled build 65 observation in
`runtime-observation-65/`; do not confuse either with a build 65 continuity proof.

### First adoption from a legacy runtime

A backend without stable provider ownership cannot transfer its process-local
pipes, pending requests or adapter state. It can adopt this implementation through
one ordinary guarded **Update and Continue** when it advertises `runtime_updates: 1`;
an idle window is not inherently required. That first transition interrupts native
execution and continues eligible saved conversations under the existing recovery
rules. It is never evidence of an uninterrupted upgrade.

Before first adoption, finish pending approvals and arrange explicit continuation
for any active Kimi, Antigravity or Muse assignments. The bounded continuation
above requires the outgoing runtime to advertise `interrupted_provider_continuation`. Preserve checkpoints and
external action outcomes. The old backend performs the shutdown drain, so a
legacy drain failure can commit the new backend with `requires_review: true`.
Inspect its exact recovery states and tool outcomes before authenticated `resume`;
uncertain submissions must never be replayed automatically. The fixed drain only
becomes available after adoption.

The legacy guard also refuses active native child turns or requests that have no
registered app conversation. Listing app conversations alone cannot rule these
out. A stopped parent can leave such children waiting on approvals that the old
interface cannot expose. Preserve their native identifiers and evidence, then
have the authorized supervisor finish or interrupt exactly those children using
native controls. A separately authorized maintenance-only parent turn can perform
that cleanup without restarting its withdrawn assignment. Do not clear activity
flags, invent registrations, approve abandoned commands, or disconnect the shared
provider to bypass the guard. Once the native blockers clear, explicitly reattach
the identical target with confirmation held and issue a new guarded update;
failed-operation evidence remains available and no new build is required.

After adoption, prove a second compatible upgrade while a real supported agent
is mid-turn: record the coordinator and executing payload change, the unchanged
transport and provider PIDs, and the unchanged native turn ID. Verify that a
long-running tool completes, output continues and no replacement submission is
made. Source tests, installation and activation are separate outcomes.

## Product contract

- Discover and download signed updates while work continues.
- Replacing or restarting a compatible desktop interface must leave active
  provider processes, tool executions, approvals, output, and queued work intact.
- Retain the running runtime's executable, Python dependencies, backend modules,
  and required resources across replacement of the application bundle.
- Keep runtime and database upgrades pending until a safe transition is possible.
  Explicitly authorized updates may perform the supervised restart described
  above. Do not interpret saved conversations as uninterrupted execution.
- A failure to prove compatibility or readiness defers activation. It must never
  silently fall back to killing agents or starting a competing database owner.
- Preserve an explicit way for the user to stop work and quit completely.
- Preserve macOS 12 support and both distributed architectures.

## Components and ownership

The desktop application owns windows, native integration, and the updater. A
separately running user process owns agent sessions and their provider clients.
The desktop can disconnect and reconnect without becoming that process's lifetime
owner. This requires no root daemon or automatic launch at login.

Runtime payloads are immutable and identified by version/content. A live payload
cannot be removed by app replacement or cleanup. Discovery and attachment must
verify the database identity, runtime protocol, and live instance; a PID alone
is insufficient. Runtime control must be restricted to the local user and
authenticated separately from untrusted web content.

The first release uses one active agent runtime for a database. Concurrent old
and new agent runtimes are outside this change's scope. An updated desktop may
attach to a compatible older runtime while its replacement remains staged.
Pending upgrades must not start a second scheduler, inbox dispatcher, or queue
consumer against the same live ownership domain.

The owning runtime executes finite CLI, hook, MCP and supervisor metadata
mutations through authenticated requests. Standalone operations hold the same
ownership lock for their finite transaction or command, preventing runtime
startup from racing a local writer. Read-only observers use query-only SQLite
snapshots. Terminal processes and managed jobs retain their own process lifetime;
their metadata calls do not transfer process supervision into the runtime.
In-flight routing, reviews, sidecars, control operations, and provider work owned
by the runtime participate in the handover boundary.

## Compatibility and activation

The desktop/runtime handshake must state a protocol version and enough capability
information to reject unsupported combinations. Updated web assets must also be
matched to that contract: reconnecting a new native wrapper to old assets alone
does not demonstrate that a web interface update took effect.

Runtime replacement requires a coordinated admission boundary, not a single
unchecked snapshot of an empty list. User messages, queued follow-ups, schedules,
inbox wakes, and other automatic starts must not race with shutdown. Pending
approvals and executing tools count as active work. Preserve accepted pending
work durably and resume its dispatch after successful replacement. If the
candidate cannot start, retain a recoverable installation and report the failure.

Incompatible protocol or database migrations defer activation. Reversible bundle
replacement does not imply that a database downgrade is safe. Do not run
destructive migrations while an older runtime is using the same database.
This applies to candidate probes and newly bundled CLI/hooks as well as the main
server: opening a store must not bypass the compatibility boundary. If installation
rolls back to an older interface, that interface must not activate a staged newer
runtime merely because its payload is present.

Store initialization conservatively fingerprints backend Python modules and
refuses mismatched code while a runtime owns the database. CLI, hook, and MCP
entrypoints authenticate the live owner and execute the requested client from
its retained payload before initializing a store. This keeps repository changes
and plugin refreshes from breaking coordination while work continues. Caller
identity, database overrides, arguments, and hook/MCP input are preserved. An
unavailable or unverified owner fails closed; direct library access still obeys
the fingerprint guard.

Runtimes advertising `client_requests: 1` execute the complete finite operation
inside the owner, using request-local identity and environment. A transport
failure after submission is never retried locally. Owner discovery may be
retried before submission during startup. Older retained runtimes continue using
their matching implementation until a safe upgrade; refreshing the launcher
alone cannot add mutation ownership to an already-running older backend.

See [conversation responsiveness](responsiveness.md) for the persistence,
query-only read, and submission receipt invariants introduced with this repair.

Owner verification uses an authenticated `identity` control request. Its response
identifies the database, runtime instance, protocol and retained payload. It does not acquire
the runtime, session or persistence readiness locks or scan the database. CLI,
hook and MCP entrypoints use the verified payload from that single handshake;
they do not request full status merely to route a command. Full status and safe
handover still perform the readiness checks. The owner lock, control-token and
instance checks, protocol check and retained-payload validation remain enforced.
An older runtime may return an authenticated `Unknown runtime control action.`
response; only that response permits fallback to its full status check. A timeout,
authentication failure or identity mismatch never permits a competing owner.

External schedulers should use the managed `~/.local/bin/agent-coord` launcher,
installed from the refreshed plugin with `agent-coord install-cli`. Installation
keeps that plugin's routing entrypoint rather than pinning one retained payload.
Refresh plugins using the procedure in [reference.md](reference.md#refresh-installed-plugins-after-changes).
Already running MCP processes retain their imported code and need a fresh
connection after plugin refresh. The lightweight handshake requires both refreshed
entrypoints and a backend that supports `identity`; an older running backend still
uses the fallback until its safe idle handover. Installing a new interface or
refreshing plugins alone does not prove backend activation. Check runtime status
after handover. Use the coordinated update operation when supported; do not
manually stop agents to force it.

## Retained payloads

Every activated backend version stays in `payloads/<digest>` so that a rollback
and every process started under an earlier version keep their files. The
serving coordinator removes superseded payloads after each committed
activation, at start and daily. It keeps the active payload, the supervisor's
own payload, the selected and pending payloads, both ends of the last update,
the two most recent superseded payloads, any payload staged within the last
hour, and any payload a live process names in its command line or environment.
It removes nothing during an update or when it cannot read a runtime record or
the process table. See [Artifact retention](reference.md#artifact-retention)
for inspection, the journal and the limits on `reports/` and `analysis/`.

## Runtime maintenance controls

Runtime state lives in a private directory beside the canonical database:
`.state.sqlite3.runtime` for a database named `state.sqlite3`. It contains retained
payloads, authenticated discovery, ownership and schema locks, and `runtime.log`.
When the log exceeds 16 MB, the daily retention run compresses it to
`runtime.log.1.gz`, keeps the three newest archives and empties the log in place.
Clients that disconnect before their reply appear as one summary line a minute.
Do not remove that directory while work is running, expose its control token, or
signal a PID copied from an old discovery file.

For a standalone candidate, the coordinator can start the runtime with admission
already closed, before any queue, scheduler, or inbox worker may dispatch:

```bash
candidate_resources='/absolute/path/Ribbon Field.app/Contents/Resources'
coord_database='/absolute/path/state.sqlite3'
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-bootstrap --resources "$candidate_resources" \
  --runtime-start-paused
```

This attaches to an already paused owner without resuming it and refuses an
already admitting owner. It cannot pause the old app-owned backend retroactively;
the initial rollout coordinator must stop that backend before bootstrapping the
new one. Ordinary app launch then attaches while maintenance remains in force.

Use the matching retained payload's Python and helper for an existing runtime.
Before its bundle is replaced, these commands can also use the candidate's
matching resources:

```bash
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-command status
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-command pause
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-command resume
env -u PYTHONHOME PYTHONPATH="$candidate_resources/backend" PYTHONNOUSERSITE=1 \
"$candidate_resources/runtime/bin/python3" -B "$candidate_resources/backend.py" \
  --db "$coord_database" --runtime-command stop
```

Pause closes new admissions without stopping work already accepted. Resume
reopens dispatch. Stop explicitly stops runtime-owned work and waits for confirmed
ownership release; use it only at the intended maintenance boundary. Its durable
proof binds the exact database and stopped instance and is invalidated on the
next startup. Missing or stale discovery is not proof that stopping succeeded.

For rollback, stop the candidate under maintenance before restoring the retained
prior bundle. Never downgrade across a newer database schema. The initial
handoff must supply exact paths and identities for both bundles and preserve
the saved conversations; restarting a conversation is not permission to repeat
an interrupted tool action.

## Signed update delivery

Use Sparkle's normal app update flow and native controls. Publish its appcast
alongside the existing versioned release artifacts. The CI release identity,
architectures, artifact URLs, sizes, archive signatures, and appcast versions must
agree. Missing production signing configuration must fail a release build rather
than silently produce an apparently update-enabled app.

The existing Developer ID signature and notarization remain required. Sparkle
archive signing is a separate trust mechanism. Keep signing keys out of source,
logs, update feeds, and the application. A development build may explicitly omit
automatic updates; it must not contact production with a placeholder key.

Automatic checks/downloads respect the user's updater preferences. Installation
must consult the runtime compatibility decision before allowing an interface
relaunch. An unavailable decision is a deferral, not permission to interrupt work.

### Signing configuration

The updater implementation pins Sparkle 2.10.1 and verifies the framework archive
before extracting it. `python3 desktop/macos/sparkle.py --fetch` prints the verified
distribution directory containing its tools. The production feed is separate for
each channel and architecture:

```text
https://downloads.ribbonfield.com/updates/alpha/arm64.xml
https://downloads.ribbonfield.com/updates/alpha/x86_64.xml
```

The same layout applies to `beta` and `stable`. Never offer an Apple Silicon-only
archive to an Intel installation.

Bootstrap the production Ed25519 key once using Sparkle's
`bin/generate_keys --account ribbon-field`. Retain the private key in Keychain and
the protected CI secret store; normal builds must never generate a replacement
identity. If exporting with `-x` for CI setup, use a private temporary file with
mode 0600, send its contents through standard input to the secret setter, then
remove it. Do not print the private key or save it in source or build artifacts.

| GitHub environment | Configuration | Purpose |
| --- | --- | --- |
| `macos-signing` | Secret `SPARKLE_PRIVATE_KEY` | Sign release archives and appcasts |
| `macos-signing` | Variable `SPARKLE_PUBLIC_KEY` | Embed and verify the intended identity |
| `macos-release` | Variable `SPARKLE_PUBLIC_KEY` | Independently verify artifacts before publishing |

Both public-key variables must be identical. The existing Apple signing and
notarization secrets remain separate. The Apple configuration and all three
Sparkle settings above were configured and verified on October 28, 2026, and
used by the successful release builds. Normal CI releases reuse them; they do
not require a local `notarytool` profile or a new signing identity.

The builder accepts `--update-feed`, `--update-public-key`, `--update-channel`,
`--update-archive`, and `--update-private-key-file`. Update archives require a
standalone Developer ID signed, notarized build. A development build with updates
disabled remains available for ordinary local checks. Test feed configuration
must not create an insecure production override.

The publisher validates exact archive size before promotion. Sparkle verifies
archive signatures but treats an appcast's declared enclosure size as advisory;
size enforcement belongs to the publisher. Feed promotion is atomic per
architecture, not across both feeds and the website manifest. An interrupted
promotion may expose the new version to one architecture first. For the alpha
release, retry publication with the same verified artifacts to finish promotion;
do not rebuild or overwrite immutable release files.

## Acceptance evidence

For a live upgrade, verify which backend each installed desktop window has actually loaded.
Launch the signed application with `--observe-window-origins /absolute/path/native.sock`
to enable a read-only Unix socket in a new, user-owned directory with mode `0700`.
Each connection returns the window IDs, top-level loopback origins and navigation readiness
sampled from WebKit. Match the socket peer PID to the signed running application, compare
every window with the staged gateway before activation, then repeat against the committed
backend. The native smoke test exercises this observation on two windows with independent
drafts. Run it with `python3 desktop/macos/smoke_test.py --origins-only --app 'Ribbon Field.app'`.

Validation uses isolated databases, runtime directories, and fake providers before
any test on real conversations. Tests must demonstrate:

1. An interface exits and reconnects while the same fake provider and runtime
   processes continue; output produced during disconnection remains available.
2. Replacement of the source app bundle does not invalidate files still required
   by the active runtime.
3. Pending approvals and tools survive reconnect; queued work is neither lost
   nor submitted twice.
4. Concurrent launches, stale discovery, and failed candidate startup do not
   create two owners or terminate an unrelated process.
5. Compatible coordinator replacement retains supported running providers and
   excludes new admissions during transfer; unsupported active providers defer a
   passive replacement and pause for an explicit one, then continue exactly once.
6. Incompatible runtime/UI combinations and invalid update metadata fail safely.
7. Both standalone packaging paths retain signature/runtime integrity; ordinary
   development builds and native smoke tests still work and clean up owned tests.
8. An independent agent reviews the resulting diff and runs its own checks.

The final release gate is an installed, signed old-to-new app update with active
test work. Unit tests or a successful build alone do not prove that gate passed.

Current evidence (October 28, 2026): 12 focused lifecycle, three schema, and
14 desktop checks pass. Native smoke confirms two successive interfaces attach
to the same live runtime, followed by explicit cleanup. A standalone arm64 test
retains the same runtime after its source app is removed and verifies retained
Python, cryptography, and Web Push imports. Independent updater
review and native compilation for both macOS 12 architectures pass. The real
Sparkle harness covers discovery, signature rejection, and installation gates,
but deliberately stops before bundle replacement.

The separate independent signed replacement run passed all 38 checks. A
Developer ID signed v1-to-v2 update preserved the runtime, fake provider, pending
approval, and queued message through actual bundle replacement. The new
interface attached to the same runtime and served its new web assets while the
backend payload remained pending. After approval, the runtime upgraded at idle
and dispatched the queued message exactly once. A subsequent v3 update verified
the real Stop Work and Quit alert, stop-before-decision helper order, exact
stopped-instance proof, rejection of missing or wrong proof, and proof removal
on fresh startup. The [independent report](../build/macos/update-validation-recovery/independent_findings.md)
records the results and earlier harness defects.

This isolated acceptance used a test bundle ID, a loopback signed feed, a public
test key, and a driver built with the testing flag. Its bundles were Developer ID
signed but not notarized or stapled. The production builder does not enable those
test paths; its signed/notarized update-archive packaging is a separate staging
gate. No real agent or live database was used.

Two observed lifecycle details remain explicit: Stop Work and Quit honors the
stop before checking a staged update, so a later refusal can leave the interface
open with work already stopped and a restart message. Also, Sparkle can install
an already prepared update after an unexpected host exit without the orderly
quit callback; the independent runtime stays alive, and the new interface must
still pass attachment compatibility checks.

The final assembled Python suite passed: 1,671 tests in 821.276 seconds, with
seven optional skips (six real Sparkle tests requiring an isolated framework
cache and one Web Push encryption test requiring optional packages). All 1,018
JavaScript tests passed without skips; plugin packaging validation and Python
compilation passed. All 430 reserved source inputs matched before and after the
passing run. Test-only corrections removed a throughput assumption from the
noisy-job test and supplied the real admission gate to the provider-usage HTTP
fixture; neither required a product fallback. The dedicated Sparkle checks and
signed replacement acceptance remain separate from the general suite.

## First rollout

1. Finish implementation, focused checks, the repository suite, and independent
   review. Resolve blocking findings and stage a separate app bundle.
2. Record the candidate identity and validation evidence. Complete signing/feed
   setup before describing customer automatic updates as operational.
   The readiness handoff includes the candidate's absolute path, version,
   architecture, content hash, completed review evidence, exact installation and
   relaunch commands, rollback procedure, and unresolved limitations.
3. Assign one coordinator to the maintenance window. Refresh the active-agent
   roster and preserve continuation context before stopping affected work. Use
   a detached one-shot controller that survives the old application's exit;
   conversations hosted by that application cannot supervise their own restart.
   A launchd controller must use an explicit plist with `RunAtLoad=true`,
   `KeepAlive=false`, and a durable completion guard so it cannot repeat cutover.
   Let the old app's active agents finish, or explicitly stop them. Prevent new
   scheduled/queued work from starting during this one-time maintenance window.
   Independently hosted terminal agents do not need to stop merely because the
   desktop is being replaced. Verify the supported admission pause and restart
   mechanism before cutover; an idle snapshot alone is insufficient.
4. Quit the old app and install the staged candidate. Reopen it and verify that
   saved conversations and settings are available.
5. Verify runtime ownership and interface reconnect behavior in the installed
   version. Resume intended work; do not blindly replay uncertain tool actions.

The first transition cannot inherit the new lifetime model retroactively. Future
compatible interface updates should preserve active work; runtime changes may
still wait for that work to finish.

## References

- [macOS distribution and release workflow](../desktop/macos/README.md)
- [Sparkle setup and archive signing](https://sparkle-project.org/documentation/)
- [Sparkle installation coordination](https://sparkle-project.org/documentation/api-reference/Protocols/SPUUpdaterDelegate.html)
