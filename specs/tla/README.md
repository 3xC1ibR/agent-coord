# TLA+ specifications

Small models of the concurrent state machines in Ribbon Field, extracted from
the code and checked with [everystate](https://github.com/mattzcarey/everystate),
a TLA+ model checker that reads TLC configuration files and needs no Java.

A model checker explores every order of steps in the model. It verifies the
model, not the code: each action carries a comment naming the function and
lines it stands for, and the regression tests named below replay the model's
counterexamples against the real implementation.

## Run the checks

```bash
cargo install everystate            # or: npm install -g everystate
python3 scripts/check_specifications.py --output build/specification-checks.json
```

`specs/tla/checks.json` lists every configuration with the verdict it must
produce. Configurations that document a known counterexample are expected to
fail with a named property. An unexpected pass fails the run as an unexpected
violation does, because either means the specification and the code have
diverged. `--workers` bounds the search threads. Nineteen configurations
finish in about a minute together; the largest of them explores 9.2 million
distinct states in 22 seconds on four threads with 1.6 GB of memory. The two
marked `slow` (`ProviderTransport.cfg` and `ProviderTransport.zero-retention.cfg`,
7 and 10 million states with a liveness property) take 2 and 6 minutes and
3.4 GB; `--skip-slow` omits them.

Line references in the specifications were confirmed against the revision that
last changed each `.tla` file. After changing a modelled function, rerun the
checks and update the action that stands for it.

## Scheduled prompts

`ScheduledPrompts.tla` models `schedules.py`: schedules addressed to one
existing conversation, the scheduler thread, provider turn events, the
persistence worker, runtime replacement and schedule changes.

Bounds: two schedules (one recurring), two occurrences each, three turns, and
one each of: a turn the provider starts on its own, a person's turn, a refused
send, a lost reply, a runtime replacement, a schedule change and a missed
occurrence.

| Property | Meaning | Result |
|---|---|---|
| `SentAtMostOnce` | The prompt of one occurrence crosses the provider boundary at most once, across retries, crashes and handovers. | Holds |
| `OneBoundSchedule` | At most one schedule of a conversation is starting or running. | Holds |
| `ReviewMeansUncertain` | A schedule is parked for review only when its delivery cannot be ruled out. | Violated before this revision (`ScheduledPrompts.baseline.cfg`); holds now |
| `CompletedMeansSubmitted` | An occurrence that was provably not submitted is never recorded as completed. | Violated before this revision; holds now |
| `CancelledIsFinal` | A cancelled schedule never changes state again. | Holds |
| `Settles`, `Recurs`, `Rests` | Every occurrence the worker picks up is eventually settled, a finished occurrence of a recurrence is advanced, and no schedule stays in flight forever. | Hold (`ScheduledPrompts.liveness.cfg`, one recurring schedule) |
| `OutcomeIsOwnTurn` | A completed schedule names the turn its own prompt started. | Open counterexample (`ScheduledPrompts.open.cfg`) |

`RefusalPolicy = "review"` reproduces the earlier behaviour: a send that the
provider transport refused before accepting it was parked for review as a
delivery that "may have started". A recurring schedule then stopped for good,
because a schedule in review with no turn accepts only cancellation. When a
turn started by the provider made the conversation busy between the claim and
the send, the schedule took that turn's identity and was recorded as completed
when it ended, without its prompt being sent. `RefusalPolicy = "release"` is
the current behaviour: a busy conversation leaves the schedule waiting, and any
other refusal fails the occurrence so that the recurrence continues.

Open: while a schedule is starting and has no turn, `ScheduledPrompts.event`
binds the next turn that starts in the conversation. A provider turn that
starts and ends between the claim and the send is recorded as the schedule's
outcome. The prompt is still delivered once. Binding only from the reply to
the scheduler's own `turn/start` closes this, at the cost that an uncertain
send whose turn did start no longer settles on its own.

Also open, and not a race: `Edit` is enabled only for a schedule that is scheduled,
missed, waiting or paused, as in `ScheduledPrompts.change`. Pause and cancel are
accepted during a run; an edit is not. An agent woken only by its own recurring
schedule is always inside that run, so it can never edit the schedule.

Not modelled: schedules that create a new conversation, two runtimes alive at
once, and the wall-clock rules for missed occurrences.

Regression tests: `tests/test_model_check_schedules.py`. Its last test records
the real scheduler's transitions and checks them with `everystate conform`.

## Inbox wake

`InboxWake.tla` models `browser_wake.py`: the claim, submission and release of
an automatic inbox wake for one conversation, delivery receipts, a person's
own message, deliberate stops, recovery operations and a runtime crash.

Bounds: two messages, one crash, one message from a person, one recovery
operation and one failed database write.

| Property | Meaning | Result |
|---|---|---|
| `AtMostOncePrompt` | The body of a message reaches the model at most once. | Holds; fails when receipts are ignored (`InboxWake.mutation.cfg`) |
| `NoWakeWhileStopped` | No wake is submitted while a deliberate stop is in force. | Holds |
| `NoWakeIntoLiveTurn` | No wake is submitted into a live provider turn. | Holds |
| `SentWasPrompted` | An attempt is recorded as sent only if the provider was prompted. | Holds |
| `NoSilentBlock` | The inbox is never blocked by a dispatch that nothing can finish while showing no pause. | Violated before this revision by a failed prepare step (`InboxWake.baseline.cfg`) |
| `AbandonedIsTransient`, `NoLostWake` | Every abandoned dispatch is eventually settled, and a waiting message is eventually claimed, delivered or shown as paused. | Open counterexample (`InboxWake.open.cfg`) |

`_claim` commits `dispatching = 1` before the provider request, and only the
dispatch's own `finally` clears it. A dispatch that never reaches that release
leaves the conversation skipped by every later wake, absent from the paused
list and refused by both recovery operations, until a person sends a message
there. This revision releases the claim when a step between the claim and the
provider request fails. Still open: the runtime exits inside `_dispatch`, or
the release itself does not commit. `InboxWake.repaired.cfg` shows that
recording the claiming runtime and settling claims whose owner provably exited
closes both; that repair adds a column and is not part of this revision.

Regression tests: `tests/test_model_check_inbox_wake.py`.

## Provider transport receipts

`ProviderTransport.tla` models `provider_transport.py` and
`coordinator_projection.py`: one coordinator, one transport owner and one
provider channel, with lost acknowledgements, recovery deliveries, coordinator
restarts and receipt retirement.

Bounds: two commands, two filler receipts, two timeouts, one coordinator
restart, two maintenance passes and two retirement batches.

| Property | Meaning | Result |
|---|---|---|
| `AtMostOnce` | The bytes of one command reach the provider at most once. | Holds, given `TailCoversInflight` |
| `WrittenIsTrue` | "Written" is recorded only for a command whose bytes reached the provider. | Holds |
| `RetainedUntilReconciled` | The owner keeps a receipt while the coordinator still lists the command as pending. | Violated before this revision with `retain_count = 0` (`ProviderTransport.reused-rowid.cfg`); holds now; fails without the pending exclusion (`ProviderTransport.without-exclusion.cfg`) |
| `UncertainStaysForReview` | An uncertain outcome is never retired and never replayed. | Holds |
| `RowidsAreOrdered` | Receipt rowids are unique and never exceed the high-water mark. | Holds |
| `EventuallyReconciled` | Every pending command eventually has a recorded outcome. | Violated before this revision (`ProviderTransport.discarded-failure.cfg`) |

Two counterexamples were real and are corrected in this revision. A recovery
pass cleared a delivery failure raised during that pass, so the failed command
stayed pending until an unrelated failure or a restart. With `retain_count = 0`,
SQLite reused the rowid of a retired newest receipt, so a later command could
be retired while pending and written twice; production retains 2000 receipts
and was not exposed.

`TailCoversInflight` is an assumption, not a result: a request still queued at
the owner is assumed to finish before 2000 newer receipts are retired. Without
it `AtMostOnce` fails (`ProviderTransport.unbounded-request-delay.cfg`). A
request waits at most 5 seconds for the channel lock, so the assumption holds
in practice.

Regression tests: `tests/test_model_check_provider_transport.py`.

## Runtime handover

`RuntimeHandover.tla` models the blue/green coordinator handover in
`desktop_runtime.py` and `runtime_update.py`: the source coordinator, the warm
candidate, the supervisor, `update.json`, the live database and its rollback
snapshot.

The default and repaired configurations check three requests, two handovers and
two crashes. After adoption the candidate becomes the source for the next update.

| Property | Result |
|---|---|
| `AtMostOneAdmitting` | At most one coordinator can accept a write. |
| `NothingAdmittedAfterFreeze` | All source write admissions have drained at freeze. |
| `NoAcknowledgedWriteLost` | Every acknowledged write survives rollback, restart and bootstrap. |
| `PreviousSchemaRestored` | A source that resumes work sees the previously committed schema. |
| `EventuallySettled` | With weak fairness, the runtime reaches a serving coordinator, a review hold or a clean stop. |

The source accepts work while the candidate interpreter imports its modules.
It then pauses admission, drains in-flight work, freezes the provider projection
and takes the rollback snapshot. Only then can the candidate open the live
database, migrate it and load the projection. It reports readiness with admission
closed. The supervisor records `committed` before releasing the candidate.
A missed activation receipt restarts that payload against the live database.
Before commitment, the supervisor discards the standby and settles the snapshot
before the source can serve again. Bootstrap uses the same recovery record.

The three durability configurations retain the defects as negative controls.
They move the snapshot ahead of preload, permit rollback after commitment, or
leave a trial unsettled on respawn. Each violates `NoAcknowledgedWriteLost`.
Removing the admission fence violates `NothingAdmittedAfterFreeze`.

Process regressions in `tests/test_model_check_runtime_handover.py` check real
HTTP acknowledgements, SQLite state, failed migrations and payload identity.
