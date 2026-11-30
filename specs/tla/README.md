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
diverged. The largest configuration explores 9.2 million distinct states in
about 22 seconds on four threads and 1.6 GB of memory; `--workers` bounds the
threads.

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
| `ReviewMeansUncertain` | A schedule is parked for review only when its delivery cannot be ruled out. | Violated before this revision (`ScheduledPromptsBaseline.cfg`); holds now |
| `CompletedMeansSubmitted` | An occurrence that was provably not submitted is never recorded as completed. | Violated before this revision; holds now |
| `CancelledIsFinal` | A cancelled schedule never changes state again. | Holds |
| `Settles`, `Recurs`, `Rests` | Every occurrence the worker picks up is eventually settled, a finished occurrence of a recurrence is advanced, and no schedule stays in flight forever. | Hold (`ScheduledPromptsLiveness.cfg`, one recurring schedule) |
| `OutcomeIsOwnTurn` | A completed schedule names the turn its own prompt started. | Open counterexample (`ScheduledPromptsOpen.cfg`) |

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
