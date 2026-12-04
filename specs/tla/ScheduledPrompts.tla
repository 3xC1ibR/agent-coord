---------------------------- MODULE ScheduledPrompts ----------------------------
(***************************************************************************)
(* Scheduled prompts addressed to one existing conversation.               *)
(*                                                                         *)
(* Extracted from plugins/agent-coord/scripts/agent_coord/schedules.py and *)
(* the parts of codex_app_server.py that feed it. Paths below are relative *)
(* to plugins/agent-coord/scripts/agent_coord/. Line numbers refer to the  *)
(* revision named in specs/tla/README.md.                                  *)
(*                                                                         *)
(* One step of the model is one indivisible step of the code: a single     *)
(* SQLite transaction, or a single update made under BrowserSessions.lock. *)
(* The scheduler worker is one thread (schedules.py:483-489), so its steps *)
(* never interleave with each other; provider events, the persistence      *)
(* worker and schedule changes made by a person or an agent interleave     *)
(* with it freely.                                                         *)
(*                                                                         *)
(* RefusalPolicy selects what the dispatcher does when send() proves that  *)
(* nothing was submitted (BrowserBusyError, BrowserNotSubmittedError):     *)
(*   "review"  - the behaviour of revision cd8fd4c: park for review.       *)
(*   "release" - the behaviour of this revision: keep waiting on a busy     *)
(*               conversation, otherwise fail the run.                     *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
  Schedules,        \* schedule ids, all with the same target_thread_id
  Recurring,        \* the subset that has a recurrence
  MaxOcc,           \* occurrences (distinct run_at values) per schedule
  MaxTurns,         \* provider turns in the conversation
  MaxNative,        \* turns the provider starts without BrowserSessions.send
  MaxUserTurns,     \* turns a person starts through BrowserSessions.send
  MaxRefusals,      \* sends refused before the submission boundary
  MaxLostReplies,   \* sends whose outcome the caller never learns
  MaxRestarts,      \* runtime replacements (crash or handover)
  MaxChanges,       \* pause / resume / cancel / edit / run_now requests
  MaxMissed,        \* occurrences that pass while the application is down
  RefusalPolicy     \* "review" or "release"

NoTurn  == 0
NoOwner == 0
Turns   == 1..MaxTurns
Occs    == 0..MaxOcc

States == {"scheduled", "waiting", "starting", "running", "completed", "failed",
           "missed", "review", "paused", "cancelled"}
InFlight == {"waiting", "starting", "running"}
Bound    == {"starting", "running"}

VARIABLES
  st,         \* scheduled_prompts.state
  rs,         \* scheduled_prompts.recurrence_status ("none" for one-time)
  occ,        \* which run_at the row currently holds
  own,        \* scheduled_prompts.owner (a runtime epoch)
  tid,        \* scheduled_prompts.turn_id
  runs,       \* scheduled_prompt_runs, keyed by (schedule, run_at)
  active,     \* BrowserSessions.active[thread]: the live turn, if any
  turnState,  \* what the provider did with each turn
  nextTurn,   \* next unused turn id
  q,          \* persistence queue for the conversation, in order
  cur,        \* work_threads.turn_id
  epoch,      \* identity of the live runtime (ScheduledPrompts.owner)
  w,          \* the scheduler thread: where it is inside _dispatch
  lock,       \* BrowserSessions._thread_lock(thread) is held by the scheduler
  used,       \* how much of each bound has been consumed
  \* Ghost variables: facts about the run that the code does not store.
  sends,      \* submissions that crossed the provider boundary, per occurrence
  delivered,  \* the turn this schedule's own submission created
  uncertain   \* the runtime cannot rule out that the prompt was submitted

vars == <<st, rs, occ, own, tid, runs, active, turnState, nextTurn, q, cur,
          epoch, w, lock, used, sends, delivered, uncertain>>

Idle == [pc |-> "idle", s |-> "none", fresh |-> FALSE, occ |-> 0, turn |-> NoTurn, bar |-> 0]

Init ==
  /\ st = [s \in Schedules |-> "scheduled"]
  /\ rs = [s \in Schedules |-> IF s \in Recurring THEN "active" ELSE "none"]
  /\ occ = [s \in Schedules |-> 0]
  /\ own = [s \in Schedules |-> NoOwner]
  /\ tid = [s \in Schedules |-> NoTurn]
  /\ runs = [s \in Schedules |-> [k \in Occs |-> "none"]]
  /\ active = NoTurn
  /\ turnState = [t \in Turns |-> "unused"]
  /\ nextTurn = 1
  /\ q = <<>>
  /\ cur = NoTurn
  /\ epoch = 1
  /\ w = Idle
  /\ lock = FALSE
  /\ used = [native |-> 0, user |-> 0, refusal |-> 0, lost |-> 0, restart |-> 0,
             change |-> 0, missed |-> 0]
  /\ sends = [s \in Schedules |-> [k \in Occs |-> 0]]
  /\ delivered = [s \in Schedules |-> [k \in Occs |-> NoTurn]]
  /\ uncertain = [s \in Schedules |-> [k \in Occs |-> FALSE]]

\* Every UPDATE that increments scheduled_prompts.version invalidates the row
\* the scheduler read before taking the claim (schedules.py:419-423).
Stale(s) == IF w.s = s THEN [w EXCEPT !.fresh = FALSE] ELSE w

\* _record_run (schedules.py:262-267) stores outcomes of recurring schedules.
Recorded(s, state) ==
  IF s \in Recurring /\ state \in {"completed", "failed", "missed", "review"}
  THEN [runs EXCEPT ![s][occ[s]] = state] ELSE runs

Spend(field) == used' = [used EXCEPT ![field] = @ + 1]

-----------------------------------------------------------------------------
(* The scheduler thread: process_once, schedules.py:339-389.                *)

\* schedules.py, process_once. A due row is claimed with its version. An
\* existing conversation moves to "waiting"; an occurrence later than its
\* starting deadline, or outside its recurrence window, moves to "missed".
ClaimDue(s) ==
  /\ w.pc = "idle" /\ st[s] = "scheduled" /\ occ[s] < MaxOcc
  /\ \/ /\ st' = [st EXCEPT ![s] = "waiting"]
        /\ UNCHANGED <<runs, used>>
     \/ /\ used.missed < MaxMissed
        /\ st' = [st EXCEPT ![s] = "missed"]
        /\ runs' = Recorded(s, "missed")
        /\ Spend("missed")
  /\ own' = [own EXCEPT ![s] = epoch]
  /\ UNCHANGED <<rs, occ, tid, active, turnState, nextTurn, q, cur, epoch, w, lock,
                 sends, delivered, uncertain>>

\* schedules.py:345-357 and _recover, 324-337. A row whose owner is gone is
\* reclaimed when nothing was sent, and otherwise reconciled from history: a
\* known terminal turn gives its outcome, anything else is parked for review.
Recover(s) ==
  /\ w.pc = "idle" /\ st[s] \in InFlight /\ own[s] # NoOwner /\ own[s] # epoch
  /\ IF st[s] = "waiting"
     THEN /\ own' = [own EXCEPT ![s] = epoch]
          /\ UNCHANGED <<st, runs, w>>
     ELSE \E outcome \in {"review"} \cup
                         (IF tid[s] # NoTurn /\ turnState[tid[s]] \in {"completed", "failed"}
                          THEN {turnState[tid[s]]} ELSE {}) :
            /\ st' = [st EXCEPT ![s] = outcome]
            /\ runs' = Recorded(s, outcome)
            /\ w' = Stale(s)
            \* _recover takes ownership, so the delayed original worker can
            \* neither send nor record another outcome.
            /\ own' = [own EXCEPT ![s] = epoch]
  /\ UNCHANGED <<rs, occ, tid, active, turnState, nextTurn, q, cur, epoch, lock, used,
                 sends, delivered, uncertain>>

\* _expire_waiting. A waiting row whose starting deadline passed, or whose
\* recurrence window closed, becomes "missed". Only the owning runtime does
\* this, outside a dispatch, so no send has been attempted for the occurrence.
\* The bound MaxMissed covers deadlines as well as downtime.
ExpireWaiting(s) ==
  /\ w.pc = "idle" /\ st[s] = "waiting" /\ own[s] = epoch
  /\ used.missed < MaxMissed
  /\ st' = [st EXCEPT ![s] = "missed"]
  /\ runs' = Recorded(s, "missed")
  /\ Spend("missed")
  /\ UNCHANGED <<rs, occ, own, tid, active, turnState, nextTurn, q, cur, epoch, w, lock,
                 sends, delivered, uncertain>>

\* _advance_recurring, schedules.py:269-298. A finished occurrence of an
\* active recurrence is replaced by the next run_at; a paused or cancelled
\* recurrence takes that status as its state.
Advance(s) ==
  /\ w.pc = "idle" /\ s \in Recurring /\ st[s] \in {"completed", "failed", "missed"}
  /\ runs' = Recorded(s, st[s])
  /\ IF rs[s] = "active"
     THEN /\ occ[s] < MaxOcc
          /\ st' = [st EXCEPT ![s] = "scheduled"]
          /\ occ' = [occ EXCEPT ![s] = @ + 1]
     ELSE /\ st' = [st EXCEPT ![s] = rs[s]]
          /\ UNCHANGED occ
  /\ own' = [own EXCEPT ![s] = NoOwner]
  /\ tid' = [tid EXCEPT ![s] = NoTurn]
  /\ UNCHANGED <<rs, active, turnState, nextTurn, q, cur, epoch, w, lock, used,
                 sends, delivered, uncertain>>

\* _dispatch, schedules.py:406-413. Under the conversation lock, read the
\* conversation; a running turn leaves the row waiting. Otherwise remember how
\* much persistence is pending (the flush barrier of line 417).
DispatchRead(s) ==
  /\ w.pc = "idle" /\ st[s] = "waiting" /\ own[s] = epoch
  /\ ~lock /\ active = NoTurn
  /\ w' = [pc |-> "flush", s |-> s, fresh |-> TRUE, occ |-> occ[s], turn |-> NoTurn, bar |-> Len(q)]
  /\ lock' = TRUE
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, active, turnState, nextTurn, q, cur, epoch,
                 used, sends, delivered, uncertain>>

\* schedules.py:417-425. After earlier events are persisted, claim the row:
\* waiting -> starting, only with the version read above and only when no
\* other schedule of this conversation is starting or running.
DispatchClaim ==
  /\ w.pc = "flush" /\ w.bar = 0
  /\ LET s == w.s IN
     IF /\ w.fresh /\ st[s] = "waiting" /\ own[s] = epoch
        /\ ~\E o \in Schedules : st[o] \in Bound
     THEN /\ st' = [st EXCEPT ![s] = "starting"]
          /\ w' = [w EXCEPT !.pc = "claimed"]
          /\ UNCHANGED lock
     ELSE /\ w' = Idle
          /\ lock' = FALSE
          /\ UNCHANGED st
  /\ UNCHANGED <<rs, occ, own, tid, runs, active, turnState, nextTurn, q, cur, epoch, used,
                 sends, delivered, uncertain>>

\* schedules.py:438 calling BrowserSessions.send(start_only=True),
\* codex_app_server.py:3309-3340 and 3493-3494, 3585-3590.
\*   Started: the provider accepts turn/start and the reply arrives.
\*   LostReply: the provider may have accepted it, the caller sees an error.
\*   Busy: a turn became active after DispatchRead (BrowserBusyError, 3494).
\*   Refused: rejected before the submission boundary
\*            (BrowserNotSubmittedError, 3336-3339; ProviderCommandRejected).
\*   Expired: _admit, called by send immediately before turn/start, finds the
\*            starting deadline or recurrence window passed; nothing is sent.
\*   ClaimLost: _admit finds that another runtime settled the occurrence.
\* Started and LostReply require _admit to pass: this runtime still owns the
\* occurrence and it is not parked for review.
Admitted(s) == own[s] = epoch /\ st[s] \in {"starting", "running", "completed", "failed"}

DispatchSend ==
  /\ w.pc = "claimed"
  /\ lock' = FALSE
  /\ LET s == w.s  k == w.occ IN
     \/ /\ ~Admitted(s)
        /\ w' = Idle
        /\ UNCHANGED <<active, turnState, q, nextTurn, sends, delivered, uncertain, used>>
     \/ /\ Admitted(s) /\ used.missed < MaxMissed
        /\ w' = [w EXCEPT !.pc = "expired"]
        /\ Spend("missed")
        /\ UNCHANGED <<active, turnState, q, nextTurn, sends, delivered, uncertain>>
     \/ /\ Admitted(s) /\ active = NoTurn /\ nextTurn <= MaxTurns
        /\ active' = nextTurn
        /\ turnState' = [turnState EXCEPT ![nextTurn] = "running"]
        /\ q' = Append(q, [k |-> "started", t |-> nextTurn, ok |-> TRUE])
        /\ nextTurn' = nextTurn + 1
        /\ sends' = [sends EXCEPT ![s][k] = @ + 1]
        /\ delivered' = [delivered EXCEPT ![s][k] = nextTurn]
        /\ uncertain' = [uncertain EXCEPT ![s][k] = TRUE]
        /\ \/ /\ w' = [w EXCEPT !.pc = "sent", !.turn = nextTurn]
              /\ UNCHANGED used
           \/ /\ used.lost < MaxLostReplies
              /\ w' = [w EXCEPT !.pc = "lost"]
              /\ Spend("lost")
     \/ /\ Admitted(s) /\ used.lost < MaxLostReplies
        /\ w' = [w EXCEPT !.pc = "lost"]
        /\ uncertain' = [uncertain EXCEPT ![s][k] = TRUE]
        /\ Spend("lost")
        /\ UNCHANGED <<active, turnState, q, nextTurn, sends, delivered>>
     \/ /\ active # NoTurn
        /\ w' = [w EXCEPT !.pc = "busy"]
        /\ UNCHANGED <<active, turnState, q, nextTurn, sends, delivered, uncertain, used>>
     \/ /\ used.refusal < MaxRefusals
        /\ w' = [w EXCEPT !.pc = "refused"]
        /\ Spend("refusal")
        /\ UNCHANGED <<active, turnState, q, nextTurn, sends, delivered, uncertain>>
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, cur, epoch>>

\* schedules.py:440-444. The reply names the turn: starting -> running.
DispatchBind ==
  /\ w.pc = "sent"
  /\ LET s == w.s IN
     IF st[s] = "starting" /\ occ[s] = w.occ /\ own[s] = epoch
     THEN /\ st' = [st EXCEPT ![s] = "running"]
          /\ tid' = [tid EXCEPT ![s] = w.turn]
     ELSE UNCHANGED <<st, tid>>
  /\ w' = Idle
  /\ UNCHANGED <<rs, occ, own, runs, active, turnState, nextTurn, q, cur, epoch, lock, used,
                 sends, delivered, uncertain>>

\* The exception handler of _dispatch with _uncertain and _unsubmitted. An
\* uncertain send is always parked for review, by the runtime that still owns
\* it, including over an outcome that event bound to another turn meanwhile;
\* the turn is cleared so a later event cannot settle the review. A send that
\* was provably not submitted follows RefusalPolicy.
SetReview(s) ==
  IF occ[s] = w.occ /\ own[s] = epoch /\ st[s] \in {"starting", "running", "completed", "failed", "review"}
  THEN /\ st' = [st EXCEPT ![s] = "review"]
       /\ runs' = Recorded(s, "review")
       /\ tid' = [tid EXCEPT ![s] = NoTurn]
  ELSE UNCHANGED <<st, runs, tid>>

\* Nothing was submitted, so no turn and no outcome recorded for this
\* occurrence can belong to it. The scheduler thread is the only one that
\* advances a recurrence, so run_at is still the one it claimed.
Unsubmitted(s, state) ==
  IF occ[s] = w.occ /\ own[s] = epoch /\ st[s] \in {"starting", "running", "completed", "failed"}
  THEN /\ st' = [st EXCEPT ![s] = state]
       /\ tid' = [tid EXCEPT ![s] = NoTurn]
       /\ runs' = IF state \in {"failed", "missed"} THEN Recorded(s, state)
                  ELSE [runs EXCEPT ![s][occ[s]] = "none"]
  ELSE UNCHANGED <<st, runs, tid>>

DispatchFailed ==
  /\ w.pc \in {"lost", "busy", "refused", "expired"}
  /\ LET s == w.s IN
     IF w.pc = "expired" THEN Unsubmitted(s, "missed")
     ELSE IF w.pc = "lost" \/ RefusalPolicy = "review"
     THEN SetReview(s)
     ELSE Unsubmitted(s, IF w.pc = "busy" THEN "waiting" ELSE "failed")
  /\ w' = Idle
  /\ UNCHANGED <<rs, occ, own, active, turnState, nextTurn, q, cur, epoch, lock, used,
                 sends, delivered, uncertain>>

-----------------------------------------------------------------------------
(* The provider and the persistence worker.                                 *)

\* BrowserSessions._event, codex_app_server.py:955-956: a turn/started
\* notification marks the conversation active under BrowserSessions.lock. It
\* does not take the conversation lock, so a turn the provider starts on its
\* own can begin between DispatchRead and DispatchSend.
NativeStart ==
  /\ active = NoTurn /\ nextTurn <= MaxTurns /\ used.native < MaxNative
  /\ active' = nextTurn
  /\ turnState' = [turnState EXCEPT ![nextTurn] = "running"]
  /\ q' = Append(q, [k |-> "started", t |-> nextTurn, ok |-> TRUE])
  /\ nextTurn' = nextTurn + 1
  /\ Spend("native")
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, cur, epoch, w, lock, sends, delivered, uncertain>>

\* BrowserSessions.send, codex_app_server.py:3309-3312: a person's message
\* takes the conversation lock, so it cannot start a turn inside _dispatch.
UserStart ==
  /\ ~lock /\ active = NoTurn /\ nextTurn <= MaxTurns /\ used.user < MaxUserTurns
  /\ active' = nextTurn
  /\ turnState' = [turnState EXCEPT ![nextTurn] = "running"]
  /\ q' = Append(q, [k |-> "started", t |-> nextTurn, ok |-> TRUE])
  /\ nextTurn' = nextTurn + 1
  /\ Spend("user")
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, cur, epoch, w, lock, sends, delivered, uncertain>>

\* codex_app_server.py:961-962: turn/completed clears the active turn.
Finish(ok) ==
  /\ active # NoTurn
  /\ turnState' = [turnState EXCEPT ![active] = IF ok THEN "completed" ELSE "failed"]
  /\ q' = Append(q, [k |-> "completed", t |-> active, ok |-> ok])
  /\ active' = NoTurn
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, nextTurn, cur, epoch, w, lock, used,
                 sends, delivered, uncertain>>

\* _persist_event, codex_app_server.py:1145-1160, then ScheduledPrompts.event,
\* schedules.py:300-322. A completion for a turn other than the recorded one
\* is dropped (1148-1151). A start binds the row whose turn_id matches, or a
\* "starting" row that has no turn yet (308-311); a completion settles the row
\* bound to that turn.
StartCandidates(t) ==
  {s \in Schedules : st[s] \in {"starting", "running", "review"}
                     /\ (tid[s] = t \/ (st[s] = "starting" /\ tid[s] = NoTurn))}
EndCandidates(t) ==
  {s \in Schedules : st[s] \in {"starting", "running", "review"} /\ tid[s] = t}

Persist ==
  /\ q # <<>>
  /\ LET e == Head(q) IN
     /\ q' = Tail(q)
     /\ IF e.k = "started"
        THEN /\ cur' = e.t
             /\ IF StartCandidates(e.t) = {}
                THEN /\ UNCHANGED <<st, tid, runs>>
                     /\ w' = [w EXCEPT !.bar = IF @ > 0 THEN @ - 1 ELSE 0]
                ELSE \E s \in StartCandidates(e.t) :
                       /\ st' = [st EXCEPT ![s] = IF @ = "review" THEN "review" ELSE "running"]
                       /\ tid' = [tid EXCEPT ![s] = e.t]
                       /\ runs' = IF st[s] = "review" THEN Recorded(s, "review") ELSE runs
                       /\ w' = [Stale(s) EXCEPT !.bar = IF @ > 0 THEN @ - 1 ELSE 0]
        ELSE /\ UNCHANGED cur
             /\ IF (cur # NoTurn /\ cur # e.t) \/ EndCandidates(e.t) = {}
                THEN /\ UNCHANGED <<st, tid, runs>>
                     /\ w' = [w EXCEPT !.bar = IF @ > 0 THEN @ - 1 ELSE 0]
                ELSE \E s \in EndCandidates(e.t) :
                       LET outcome == IF e.ok THEN "completed" ELSE "failed" IN
                       /\ st' = [st EXCEPT ![s] = outcome]
                       /\ runs' = Recorded(s, outcome)
                       /\ UNCHANGED tid
                       /\ w' = [Stale(s) EXCEPT !.bar = IF @ > 0 THEN @ - 1 ELSE 0]
  /\ UNCHANGED <<rs, occ, own, active, turnState, nextTurn, epoch, lock, used,
                 sends, delivered, uncertain>>

-----------------------------------------------------------------------------
(* Runtime replacement.                                                     *)

\* ScheduledPrompts.close, schedules.py:491-496, and a new instance with a new
\* owner (line 26). A handover joins the worker and drains persistence; a
\* crash can stop the worker anywhere and loses the pending queue. A crash
\* after the claim leaves the outcome of that send unknown to the next runtime.
Handover ==
  /\ used.restart < MaxRestarts /\ w.pc = "idle" /\ q = <<>>
  /\ epoch' = epoch + 1
  /\ Spend("restart")
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, active, turnState, nextTurn, q, cur, w, lock,
                 sends, delivered, uncertain>>

Crash ==
  /\ used.restart < MaxRestarts
  /\ epoch' = epoch + 1
  /\ q' = <<>>
  /\ w' = Idle
  /\ lock' = FALSE
  /\ uncertain' = IF w.pc \in {"claimed", "sent", "lost", "busy", "refused", "expired"}
                  THEN [uncertain EXCEPT ![w.s][w.occ] = TRUE] ELSE uncertain
  /\ Spend("restart")
  /\ UNCHANGED <<st, rs, occ, own, tid, runs, active, turnState, nextTurn, cur, sends, delivered>>

-----------------------------------------------------------------------------
(* ScheduledPrompts.change, schedules.py:174-232. Each request is one       *)
(* transaction that checks the current version, so it sees current state.   *)

Pause(s) ==
  /\ s \in Recurring /\ rs[s] = "active"
  /\ rs' = [rs EXCEPT ![s] = "paused"]
  /\ st' = [st EXCEPT ![s] = IF @ \in Bound \/ @ = "review" THEN @ ELSE "paused"]
  /\ UNCHANGED <<occ, own, tid>>

Resume(s) ==
  /\ s \in Recurring /\ rs[s] = "paused" /\ st[s] # "review"
  /\ rs' = [rs EXCEPT ![s] = "active"]
  /\ IF st[s] \in Bound
     THEN UNCHANGED <<st, occ, own, tid>>
     ELSE /\ occ[s] < MaxOcc
          /\ st' = [st EXCEPT ![s] = "scheduled"]
          /\ occ' = [occ EXCEPT ![s] = @ + 1]
          /\ own' = [own EXCEPT ![s] = NoOwner]
          /\ tid' = [tid EXCEPT ![s] = NoTurn]

Cancel(s) ==
  /\ IF s \in Recurring
     THEN /\ rs[s] # "cancelled"
          /\ rs' = [rs EXCEPT ![s] = "cancelled"]
          /\ st' = [st EXCEPT ![s] = IF @ \in Bound THEN @ ELSE "cancelled"]
     ELSE /\ st[s] \in {"scheduled", "missed", "waiting", "paused"}
          /\ st' = [st EXCEPT ![s] = "cancelled"]
          /\ UNCHANGED rs
  /\ UNCHANGED <<occ, own, tid>>

Edit(s) ==
  /\ st[s] \in {"scheduled", "missed", "waiting", "paused"} /\ occ[s] < MaxOcc
  /\ st' = [st EXCEPT ![s] = IF rs[s] = "paused" THEN "paused" ELSE "scheduled"]
  /\ occ' = [occ EXCEPT ![s] = @ + 1]
  /\ own' = [own EXCEPT ![s] = NoOwner]
  /\ tid' = [tid EXCEPT ![s] = NoTurn]
  /\ UNCHANGED rs

RunNow(s) ==
  /\ st[s] = "missed" /\ occ[s] < MaxOcc
  /\ st' = [st EXCEPT ![s] = "scheduled"]
  /\ occ' = [occ EXCEPT ![s] = @ + 1]
  /\ UNCHANGED <<rs, own, tid>>

Change(s) ==
  /\ used.change < MaxChanges
  /\ Pause(s) \/ Resume(s) \/ Cancel(s) \/ Edit(s) \/ RunNow(s)
  /\ w' = Stale(s)
  /\ Spend("change")
  /\ UNCHANGED <<runs, active, turnState, nextTurn, q, cur, epoch, lock, sends, delivered, uncertain>>

-----------------------------------------------------------------------------
Worker ==
  \/ \E s \in Schedules : ClaimDue(s) \/ Recover(s) \/ Advance(s) \/ DispatchRead(s) \/ ExpireWaiting(s)
  \/ DispatchClaim \/ DispatchSend \/ DispatchBind \/ DispatchFailed

Next ==
  \/ Worker
  \/ Persist
  \/ NativeStart \/ UserStart
  \/ \E ok \in BOOLEAN : Finish(ok)
  \/ Handover \/ Crash
  \/ \E s \in Schedules : Change(s)

\* Fairness: the worker loop runs every second, persistence drains, and a
\* running turn ends. Starts, refusals, lost replies, restarts and changes are
\* never required to happen.
Fairness ==
  /\ \A s \in Schedules : WF_vars(Recover(s)) /\ WF_vars(Advance(s)) /\ SF_vars(DispatchRead(s))
  /\ WF_vars(DispatchClaim) /\ WF_vars(DispatchBind) /\ WF_vars(DispatchFailed)
  /\ WF_vars(DispatchSend)
  /\ WF_vars(Persist)
  /\ WF_vars(\E ok \in BOOLEAN : Finish(ok))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Properties.                                                              *)

TypeOK ==
  /\ st \in [Schedules -> States]
  /\ rs \in [Schedules -> {"none", "active", "paused", "cancelled"}]
  /\ occ \in [Schedules -> Occs]
  /\ own \in [Schedules -> 0..(MaxRestarts + 1)]
  /\ tid \in [Schedules -> 0..MaxTurns]
  /\ active \in 0..MaxTurns
  /\ turnState \in [Turns -> {"unused", "running", "completed", "failed"}]
  /\ epoch \in 1..(MaxRestarts + 1)
  /\ lock \in BOOLEAN
  /\ w.pc \in {"idle", "flush", "claimed", "sent", "lost", "busy", "refused", "expired"}

\* "Never retry an uncertain delivery" (schedules.py:1): the prompt of one
\* occurrence crosses the provider boundary at most once.
SentAtMostOnce == \A s \in Schedules : \A k \in Occs : sends[s][k] <= 1

\* "Recurring runs never overlap": at most one schedule of a conversation is
\* starting or running.
OneBoundSchedule == Cardinality({s \in Schedules : st[s] \in Bound}) <= 1

\* "An uncertain send stops the recurrence for review": review is reserved for
\* occurrences whose delivery the runtime cannot rule out. A prompt that was
\* provably not submitted never needs review.
ReviewMeansUncertain ==
  \A s \in Schedules : st[s] = "review" => uncertain[s][occ[s]]

\* The same rule for success: once the dispatcher has finished with an
\* occurrence, it is recorded as completed only if its prompt may have been
\* submitted. An occurrence that was provably not submitted is never completed.
CompletedMeansSubmitted ==
  \A s \in Schedules : (w.s # s /\ st[s] = "completed") => uncertain[s][occ[s]]

\* The stricter attribution rule, which does not hold (ScheduledPrompts.open.cfg):
\* a completed schedule names the turn its own prompt started, and that turn
\* completed.
OutcomeIsOwnTurn ==
  \A s \in Schedules :
    (w.s # s /\ st[s] = "completed") =>
      /\ tid[s] # NoTurn
      /\ tid[s] = delivered[s][occ[s]]
      /\ turnState[tid[s]] = "completed"

\* A cancelled schedule is never sent again.
CancelledIsFinal ==
  [][\A s \in Schedules : st[s] = "cancelled" => st'[s] = "cancelled"]_vars

\* Every occurrence that the worker picked up is eventually settled: it does
\* not stay waiting, starting or running forever.
Settles ==
  \A s \in Schedules : (st[s] \in InFlight) ~> (st[s] \notin InFlight)

\* A finished occurrence of a recurrence is always advanced: the schedule does
\* not stay completed, failed or missed. It returns to "scheduled", takes its
\* paused or cancelled status, or (after a refusal on a busy conversation)
\* waits again.
Recurs ==
  \A s \in Recurring :
    (st[s] \in {"completed", "failed", "missed"}) ~> (st[s] \notin {"completed", "failed", "missed"})

\* Every schedule comes to rest. The only resting states that end an active
\* recurrence are "review" (delivery uncertain) and the statuses a person chose.
Rests ==
  \A s \in Schedules : <>[](st[s] \notin InFlight)
=============================================================================
