---------------------------- MODULE InboxWake ----------------------------
(***************************************************************************)
(* Inbox wake of one Ribbon Field app conversation.                        *)
(*                                                                         *)
(* Extracted from plugins/agent-coord/scripts/agent_coord at cd8fd4c:      *)
(*   browser_wake.py       BrowserInboxWake (claim, dispatch, pause)       *)
(*   codex_app_server.py   BrowserSessions.send/_send/_event/_persist_event *)
(*   message_delivery.py   MessageDelivery (delivery receipts, hook path)  *)
(*   hook.py               provider hooks that deliver the inbox mid-turn  *)
(*                                                                         *)
(* One conversation is modelled.  Every table row and lock in the code is  *)
(* keyed by thread_id and _dispatch holds that conversation's lock         *)
(* (browser_wake.py:638), so conversations do not constrain one another.   *)
(*                                                                         *)
(* Durable variables are SQLite rows and survive a runtime crash.          *)
(* Volatile variables are runtime process memory and are lost by a crash.  *)
(* The provider process is owned by a separate transport and may survive.  *)
(*                                                                         *)
(* Not modelled: transient pre-submit retries with backoff, reviews,       *)
(* queued user messages, close requests, closures, sidecars, archived      *)
(* conversations, the size bound of a batch, a second live runtime, and    *)
(* the automatic release of an in-process uncertain pause.                 *)
(*                                                                         *)
(* File and line citations refer to cd8fd4c.  GuardedPrepare = TRUE is the  *)
(* guarded prepare step added in this revision.  ReleaseStranded = TRUE     *)
(* describes a proposed repair that is not part of this revision.          *)
(*                                                                         *)
(* Checks (everystate 0.4.4):                                              *)
(*   InboxWake.cfg            this revision; the safety invariants hold    *)
(*   InboxWake.baseline.cfg   cd8fd4c; NoSilentBlock is violated in 5      *)
(*                            steps by a failed prepare step               *)
(*   InboxWake.open.cfg       this revision; NoSilentBlock is still        *)
(*                            violated when the runtime exits in _dispatch *)
(*   InboxWake.repaired.cfg   with the proposed repair; every invariant    *)
(*                            and both liveness properties hold            *)
(*   InboxWake.mutation.cfg   receipts ignored; AtMostOncePrompt fails     *)
(* Regression tests: tests/test_model_check_inbox_wake.py                  *)
(***************************************************************************)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS
  Messages,              \* action_required messages addressed to the conversation
  MaxCrashes,            \* runtime crashes (each followed by a restart)
  MaxUserSends,          \* direct user inputs
  MaxRecoveries,         \* explicit recover / recover_wake operations
  ImmediateReceipt,      \* TRUE: Codex confirms delivery on the turn/start response
  MaxDbFailures,         \* database writes of the dispatch that fail (busy or admission timeout)
  GuardedPrepare,        \* FALSE: code at cd8fd4c.  TRUE: this revision; a failure between the claim
                         \* and the provider request releases the claim (browser_wake.py:681-701)
  ReleaseStranded,       \* FALSE: this revision.  TRUE: a proposed BrowserInboxWake._release_stranded
                         \* that settles a dispatch whose runtime exited
  ReceiptsBlockReplay    \* TRUE: code.  FALSE: mutation, the wake path ignores delivery receipts
                         \* (NOT EXISTS message_delivery_attempts at browser_wake.py:591,599
                         \* and message_delivery.py:39,80)

VARIABLES
  \* ---- durable: messages, message_wake_attempts, message_delivery_attempts
  msg,          \* "unsent" | "pending" (delivered_at IS NULL) | "delivered"
  wakeAtt,      \* message_wake_attempts.outcome: "none" | "claimed" | "sent" | "failed"
  delAtt,       \* message_delivery_attempts: "none" | "reserved" (no provider turn yet) |
                \* "bound" (held by the running provider turn) | "submitted" | "failed"
  \* ---- durable: browser_inbox_wake, sessions, work_threads
  paused, kind, dispatching,
  turnActive,   \* sessions.turn_active
  lastTurn,     \* status of the latest recorded turn
  stopReq,      \* turn_stop_requests row for the latest turn
  recovered,    \* browser_inbox_wake.recovery_turn_id names the latest turn
  \* ---- volatile: runtime process memory
  pc,           \* position of the wake worker inside _dispatch
  batch,        \* message ids held by the in-flight dispatch
  active,       \* BrowserSessions.active: "no" | "starting" | "running"
  queue,        \* lifecycle events accepted by _event and not yet committed
  \* ---- provider
  prov,         \* "idle" | "running"
  nativeLast,   \* status of the provider's own latest turn
  \* ---- observation and bounds
  prompted,     \* times the body of a message was placed in front of the model
  wokeStopped,  \* a wake turn was submitted while a deliberate Stop held the inbox
  wokeLive,     \* a wake turn was submitted while the provider was running a turn
  crashes, userSends, recoveries, dbFailures

vars == <<msg, wakeAtt, delAtt, paused, kind, dispatching, turnActive, lastTurn,
          stopReq, recovered, pc, batch, active, queue, prov, nativeLast,
          prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

Kinds     == {"none", "stop", "failure", "uncertain", "pre_submit"}
Terminal  == {"completed", "failed", "interrupted"}
Statuses  == {"none", "running"} \cup Terminal

TypeOK ==
  /\ msg \in [Messages -> {"unsent", "pending", "delivered"}]
  /\ wakeAtt \in [Messages -> {"none", "claimed", "sent", "failed"}]
  /\ delAtt \in [Messages -> {"none", "reserved", "bound", "submitted", "failed"}]
  /\ paused \in BOOLEAN /\ kind \in Kinds /\ dispatching \in BOOLEAN
  /\ turnActive \in BOOLEAN /\ lastTurn \in Statuses
  /\ stopReq \in BOOLEAN /\ recovered \in BOOLEAN
  /\ pc \in {"idle", "checked", "claimed", "prepared", "starting", "reserved", "accepted", "completing"}
  /\ batch \subseteq Messages
  /\ active \in {"no", "starting", "running"}
  /\ queue \in Seq({"started"} \cup Terminal) /\ Len(queue) <= 2
  /\ prov \in {"idle", "running"} /\ nativeLast \in Statuses
  /\ prompted \in [Messages -> 0..2]
  /\ wokeStopped \in BOOLEAN /\ wokeLive \in BOOLEAN
  /\ crashes \in 0..MaxCrashes /\ userSends \in 0..MaxUserSends /\ recoveries \in 0..MaxRecoveries
  /\ dbFailures \in 0..MaxDbFailures

Init ==
  /\ msg = [m \in Messages |-> "unsent"]
  /\ wakeAtt = [m \in Messages |-> "none"]
  /\ delAtt = [m \in Messages |-> "none"]
  /\ paused = FALSE /\ kind = "none" /\ dispatching = FALSE
  /\ turnActive = FALSE /\ lastTurn = "none" /\ stopReq = FALSE /\ recovered = FALSE
  /\ pc = "idle" /\ batch = {} /\ active = "no" /\ queue = <<>>
  /\ prov = "idle" /\ nativeLast = "none"
  /\ prompted = [m \in Messages |-> 0]
  /\ wokeStopped = FALSE /\ wokeLive = FALSE
  /\ crashes = 0 /\ userSends = 0 /\ recoveries = 0 /\ dbFailures = 0

Bump(set) == [m \in Messages |-> IF m \in set /\ prompted[m] < 2 THEN prompted[m] + 1 ELSE prompted[m]]

\* _save_pause, browser_wake.py:91-102: a deliberate Stop is never overwritten.
PauseKind(new) == IF kind = "stop" THEN "stop" ELSE new

\* _eligible, browser_wake.py:521-554 (reviews, archive, queue and close gates omitted).
Eligible(submitting) ==
  /\ ~paused
  /\ (submitting \/ ~dispatching)
  /\ ~turnActive

\* Rows returned by the discovery query, browser_wake.py:618-624.
Unclaimed == {m \in Messages : msg[m] = "pending" /\ wakeAtt[m] = "none" /\ delAtt[m] = "none"}

\* store.send_message: a peer queues an action_required message.
SendMessage(m) ==
  /\ msg[m] = "unsent"
  /\ msg' = [msg EXCEPT ![m] = "pending"]
  /\ UNCHANGED <<wakeAtt, delAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq,
                 recovered, pc, batch, active, queue, prov, nativeLast, prompted,
                 wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

(***************************************************************************)
(* Wake worker: BrowserInboxWake._dispatch, browser_wake.py:635-750.       *)
(***************************************************************************)

\* browser_wake.py:638-675.  Persistence barrier, advisory eligibility, the
\* in-memory active check, the provider read, and the terminal-turn guard.
WCheck ==
  /\ pc = "idle" /\ queue = <<>> /\ Unclaimed # {}
  /\ Eligible(FALSE) /\ active = "no" /\ prov = "idle"
  /\ IF lastTurn \in {"failed", "interrupted"} /\ ~recovered
       THEN /\ paused' = TRUE                                   \* browser_wake.py:659-675
            /\ kind' = PauseKind(IF stopReq THEN "stop" ELSE "failure")
            /\ pc' = "idle"
       ELSE /\ pc' = "checked"
            /\ UNCHANGED <<paused, kind>>
  /\ UNCHANGED <<msg, wakeAtt, delAtt, dispatching, turnActive, lastTurn, stopReq, recovered,
                 batch, active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, recoveries, dbFailures>>

\* _claim, browser_wake.py:584-613.  One BEGIN IMMEDIATE transaction.
WClaim ==
  /\ pc = "checked"
  /\ LET cand == {m \in Messages : msg[m] = "pending" /\ wakeAtt[m] = "none"
                                    /\ (ReceiptsBlockReplay => delAtt[m] = "none")}
     IN IF Eligible(FALSE) /\ cand # {}
          THEN /\ dispatching' = TRUE
               /\ wakeAtt' = [m \in Messages |-> IF m \in cand THEN "claimed" ELSE wakeAtt[m]]
               /\ batch' = cand
               /\ pc' = "claimed"
          ELSE /\ pc' = "idle"
               /\ UNCHANGED <<dispatching, wakeAtt, batch>>
  /\ UNCHANGED <<msg, delAtt, paused, kind, turnActive, lastTurn, stopReq, recovered, active,
                 queue, prov, nativeLast, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* MessageDelivery.prepare and the overflow release, browser_wake.py:679-691.
WPrepare ==
  /\ pc = "claimed"
  /\ LET included == {m \in batch : msg[m] = "pending" /\ (ReceiptsBlockReplay => delAtt[m] = "none")}
     IN /\ wakeAtt' = [m \in Messages |-> IF m \in batch \ included /\ wakeAtt[m] = "claimed"
                                           THEN "none" ELSE wakeAtt[m]]
        /\ IF included = {}
             THEN /\ dispatching' = FALSE /\ batch' = {} /\ pc' = "idle"
             ELSE /\ batch' = included /\ pc' = "prepared" /\ UNCHANGED dispatching
  /\ UNCHANGED <<msg, delAtt, paused, kind, turnActive, lastTurn, stopReq, recovered, active,
                 queue, prov, nativeLast, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* MessageDelivery.prepare or the overflow release raises between the claim
\* and the try block, browser_wake.py:681-690.  At cd8fd4c the exception
\* leaves _dispatch with the claim committed.  The repair releases the claim
\* through _not_submitted: a backoff retry, or a pre_submit pause.
WPrepareFails ==
  /\ pc = "claimed" /\ dbFailures < MaxDbFailures
  /\ dbFailures' = dbFailures + 1
  /\ IF GuardedPrepare
       THEN /\ wakeAtt' = [m \in Messages |-> IF m \in batch /\ wakeAtt[m] = "claimed" THEN "none" ELSE wakeAtt[m]]
            /\ dispatching' = FALSE
            /\ \E pause \in BOOLEAN :
                 IF pause /\ kind # "stop" THEN paused' = TRUE /\ kind' = "pre_submit"
                                           ELSE UNCHANGED <<paused, kind>>
       ELSE UNCHANGED <<wakeAtt, dispatching, paused, kind>>
  /\ batch' = {} /\ pc' = "idle"
  /\ UNCHANGED <<msg, delAtt, turnActive, lastTurn, stopReq, recovered, active, queue, prov, nativeLast,
                 prompted, wokeStopped, wokeLive, crashes, userSends, recoveries>>

\* can_submit, browser_wake.py:572-582, as called by _send at
\* codex_app_server.py:3429 and :3455, then the active check at :3493-3501.
CanSubmit ==
  /\ Eligible(TRUE)
  /\ \E m \in Messages : wakeAtt[m] = "claimed" /\ msg[m] = "pending"

\* BrowserBusyError: the claim is released, browser_wake.py:704-710 and :748-750.
ReleaseBusy ==
  /\ wakeAtt' = [m \in Messages |-> IF m \in batch /\ wakeAtt[m] = "claimed" THEN "none" ELSE wakeAtt[m]]
  /\ dispatching' = FALSE /\ batch' = {} /\ pc' = "idle"

\* BrowserNotSubmittedError: _not_submitted with a non-transient error,
\* browser_wake.py:196-217 and :711-716.
NotSubmitted ==
  /\ wakeAtt' = [m \in Messages |-> IF m \in batch /\ wakeAtt[m] = "claimed" THEN "none" ELSE wakeAtt[m]]
  /\ IF kind = "stop" THEN UNCHANGED <<paused, kind>>
                      ELSE paused' = TRUE /\ kind' = "pre_submit"
  /\ dispatching' = FALSE /\ batch' = {} /\ pc' = "idle"

WSubmit ==
  /\ pc = "prepared" /\ queue = <<>>
  /\ IF CanSubmit /\ active = "no"
       THEN /\ active' = "starting" /\ pc' = "starting"
            /\ UNCHANGED <<wakeAtt, dispatching, batch>>
       ELSE /\ ReleaseBusy /\ UNCHANGED active
  /\ UNCHANGED <<msg, delAtt, paused, kind, turnActive, lastTurn, stopReq, recovered, queue, prov,
                 nativeLast, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* MessageDelivery.attempted, message_delivery.py:70-83, called at
\* codex_app_server.py:3590 before the provider request.
WReserve ==
  /\ pc = "starting"
  /\ IF \A m \in batch : msg[m] = "pending" /\ (ReceiptsBlockReplay => delAtt[m] = "none")
       THEN /\ delAtt' = [m \in Messages |-> IF m \in batch THEN "reserved" ELSE delAtt[m]]
            /\ pc' = "reserved"
            /\ UNCHANGED <<wakeAtt, paused, kind, dispatching, batch, active>>
       ELSE /\ NotSubmitted /\ active' = "no" /\ UNCHANGED delAtt
  /\ UNCHANGED <<msg, turnActive, lastTurn, stopReq, recovered, queue, prov, nativeLast, prompted,
                 wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* turn/start accepted and answered, codex_app_server.py:3597-3631.
WRpcAccepted ==
  /\ pc = "reserved"
  /\ prov' = "running" /\ nativeLast' = "running"
  /\ prompted' = Bump(batch)
  /\ wokeStopped' = (wokeStopped \/ (paused /\ kind = "stop"))
  /\ wokeLive' = (wokeLive \/ prov = "running")
  /\ active' = "running" /\ queue' = Append(queue, "started")
  /\ IF ImmediateReceipt                                        \* codex_app_server.py:3605-3607
       THEN /\ delAtt' = [m \in Messages |-> IF m \in batch THEN "submitted" ELSE delAtt[m]]
            /\ msg' = [m \in Messages |-> IF m \in batch THEN "delivered" ELSE msg[m]]
       ELSE /\ delAtt' = [m \in Messages |-> IF m \in batch THEN "bound" ELSE delAtt[m]]  \* MessageDelivery.bind
            /\ UNCHANGED msg
  /\ pc' = "accepted"
  /\ UNCHANGED <<wakeAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq, recovered, batch,
                 crashes, userSends, recoveries, dbFailures>>

\* ProviderCommandRejected: proven not submitted, codex_app_server.py:3599-3601,
\* MessageDelivery.release at browser_wake.py:712.
WRpcRejected ==
  /\ pc = "reserved"
  /\ delAtt' = [m \in Messages |-> IF m \in batch /\ delAtt[m] = "reserved" THEN "none" ELSE delAtt[m]]
  /\ NotSubmitted /\ active' = "no"
  /\ UNCHANGED <<msg, turnActive, lastTurn, stopReq, recovered, queue, prov, nativeLast, prompted,
                 wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* Any other failure of the request: the outcome is unknown.  delivery.failed
\* and _pause_uncertain, browser_wake.py:104-114 and :717-743.  The provider
\* either received the prompt (response lost) or did not.
WRpcUncertain(received) ==
  /\ pc = "reserved"
  /\ IF received
       THEN /\ prov' = "running" /\ nativeLast' = "running" /\ prompted' = Bump(batch)
            /\ active' = "running" /\ queue' = Append(queue, "started")
            /\ wokeStopped' = (wokeStopped \/ (paused /\ kind = "stop"))
            /\ wokeLive' = (wokeLive \/ prov = "running")
       ELSE /\ active' = "no"
            /\ UNCHANGED <<prov, nativeLast, prompted, queue, wokeStopped, wokeLive>>
  /\ delAtt' = [m \in Messages |-> IF m \in batch /\ delAtt[m] = "reserved" THEN "failed" ELSE delAtt[m]]
  /\ wakeAtt' = [m \in Messages |-> IF m \in batch /\ wakeAtt[m] = "claimed" THEN "failed" ELSE wakeAtt[m]]
  /\ paused' = TRUE /\ kind' = PauseKind("uncertain")
  /\ dispatching' = FALSE /\ batch' = {} /\ pc' = "idle"
  /\ UNCHANGED <<msg, turnActive, lastTurn, stopReq, recovered, crashes, userSends, recoveries, dbFailures>>

\* store.complete_wake_attempts(outcome="sent"), browser_wake.py:745.
WComplete ==
  /\ pc = "accepted"
  /\ wakeAtt' = [m \in Messages |-> IF m \in batch /\ wakeAtt[m] = "claimed" THEN "sent" ELSE wakeAtt[m]]
  /\ pc' = "completing"
  /\ UNCHANGED <<msg, delAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq, recovered,
                 batch, active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, recoveries, dbFailures>>

\* The finally clause, browser_wake.py:748-750.  A separate commit.
WFinally ==
  /\ pc = "completing"
  /\ dispatching' = FALSE /\ batch' = {} /\ pc' = "idle"
  /\ UNCHANGED <<msg, wakeAtt, delAtt, paused, kind, turnActive, lastTurn, stopReq, recovered,
                 active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, recoveries, dbFailures>>

\* The write of the finally clause fails; the exception leaves _dispatch.
WFinallyFails ==
  /\ pc = "completing" /\ dbFailures < MaxDbFailures
  /\ dbFailures' = dbFailures + 1
  /\ batch' = {} /\ pc' = "idle"
  /\ UNCHANGED <<msg, wakeAtt, delAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq, recovered,
                 active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, recoveries>>

(***************************************************************************)
(* Provider and lifecycle bookkeeping.                                     *)
(***************************************************************************)

\* The provider ends its turn.  _event updates memory at once and queues the
\* database work, codex_app_server.py:961-969 and :1031.  With no attached
\* runtime only the provider's own history records the end.
TurnEnds(status) ==
  /\ prov = "running"
  /\ status = "interrupted" => stopReq
  /\ prov' = "idle" /\ nativeLast' = status
  /\ IF active = "running"
       THEN active' = "no" /\ queue' = Append(queue, status)
       ELSE UNCHANGED <<active, queue>>
  /\ UNCHANGED <<msg, wakeAtt, delAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq,
                 recovered, pc, batch, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* Outcome of a turn for the receipts it holds: provider output or the Stop
\* hook confirms them (codex_app_server.py:914-924, message_delivery.py:122-143);
\* an unsuccessful end leaves them unconfirmed with an error.  A receipt
\* reserved by a dispatch that never reached the provider belongs to no turn
\* and is never settled here.
SettleReceipts(status) ==
  IF status = "completed"
    THEN /\ delAtt' = [m \in Messages |-> IF delAtt[m] = "bound" THEN "submitted" ELSE delAtt[m]]
         /\ msg' = [m \in Messages |-> IF delAtt[m] = "bound" THEN "delivered" ELSE msg[m]]
    ELSE /\ delAtt' = [m \in Messages |-> IF delAtt[m] = "bound" THEN "failed" ELSE delAtt[m]]
         /\ UNCHANGED msg

\* _persist_event, codex_app_server.py:1145-1194.
Persist ==
  /\ queue # <<>>
  /\ LET event == Head(queue)
     IN /\ queue' = Tail(queue)
        /\ IF event = "started"
             THEN /\ turnActive' = TRUE /\ lastTurn' = "running" /\ recovered' = FALSE
                  /\ UNCHANGED <<msg, delAtt, paused, kind>>
             ELSE /\ turnActive' = FALSE /\ lastTurn' = event /\ UNCHANGED recovered
                  /\ SettleReceipts(event)
                  /\ IF event = "completed" THEN UNCHANGED <<paused, kind>>
                     ELSE paused' = TRUE /\ kind' = PauseKind(IF stopReq THEN "stop" ELSE "failure")
  /\ UNCHANGED <<wakeAtt, dispatching, stopReq, pc, batch, active, prov, nativeLast, prompted,
                 wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* A provider hook delivers the inbox inside a running turn, hook.py:56-66 and
\* message_delivery.py:145-151.  It runs in the hook process and consults
\* delivery receipts only, never message_wake_attempts.
HookDeliver ==
  /\ prov = "running"
  /\ LET free == {m \in Messages : msg[m] = "pending" /\ delAtt[m] = "none"}
     IN /\ free # {}
        /\ delAtt' = [m \in Messages |-> IF m \in free THEN "bound" ELSE delAtt[m]]
        /\ prompted' = Bump(free)
  /\ UNCHANGED <<msg, wakeAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq, recovered,
                 pc, batch, active, queue, prov, nativeLast, wokeStopped, wokeLive,
                 crashes, userSends, recoveries, dbFailures>>

(***************************************************************************)
(* User and supervisor.  Each takes the conversation lock, so none can run *)
(* while the wake worker is inside _dispatch.                              *)
(***************************************************************************)

\* BrowserInboxWake.resume, browser_wake.py:116-129, applied with accepted
\* user input at codex_app_server.py:3697-3700.
UserSend ==
  /\ pc = "idle" /\ queue = <<>> /\ userSends < MaxUserSends
  /\ active # "starting"
  /\ IF active = "running"
       THEN UNCHANGED <<prov, nativeLast, active, queue>>            \* turn/steer
       ELSE /\ prov = "idle"
            /\ prov' = "running" /\ nativeLast' = "running"
            /\ active' = "running" /\ queue' = Append(queue, "started")
  /\ paused' = FALSE /\ kind' = "none" /\ dispatching' = FALSE
  /\ userSends' = userSends + 1
  /\ UNCHANGED <<msg, wakeAtt, delAtt, turnActive, lastTurn, stopReq, recovered, pc, batch,
                 prompted, wokeStopped, wokeLive, crashes, recoveries, dbFailures>>

\* BrowserSessions.interrupt, codex_app_server.py:3748-3759.
UserStop ==
  /\ pc = "idle" /\ active = "running" /\ ~stopReq
  /\ stopReq' = TRUE /\ paused' = TRUE /\ kind' = "stop"
  /\ UNCHANGED <<msg, wakeAtt, delAtt, dispatching, turnActive, lastTurn, recovered, pc, batch,
                 active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, recoveries, dbFailures>>

\* recover_wake, browser_wake.py:372-419: release a pre_submit or uncertain pause.
RecoverWake ==
  /\ pc = "idle" /\ queue = <<>> /\ recoveries < MaxRecoveries
  /\ paused /\ kind \in {"pre_submit", "uncertain"}
  /\ ~dispatching /\ ~turnActive /\ active = "no" /\ prov = "idle"
  /\ paused' = FALSE /\ kind' = "none"
  /\ recoveries' = recoveries + 1
  /\ UNCHANGED <<msg, wakeAtt, delAtt, dispatching, turnActive, lastTurn, stopReq, recovered, pc,
                 batch, active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, dbFailures>>

\* recover, browser_wake.py:421-500: a supervisor authorizes fresh work after
\* a failed turn.  It requires a fresh unclaimed message.
RecoverFailure ==
  /\ pc = "idle" /\ queue = <<>> /\ recoveries < MaxRecoveries
  /\ paused /\ kind = "failure" /\ ~dispatching
  /\ active = "no" /\ prov = "idle" /\ lastTurn \in Terminal
  /\ \E m \in Messages : msg[m] = "pending" /\ wakeAtt[m] = "none"
  /\ paused' = FALSE /\ kind' = "none" /\ recovered' = TRUE
  /\ recoveries' = recoveries + 1
  /\ UNCHANGED <<msg, wakeAtt, delAtt, dispatching, turnActive, lastTurn, stopReq, pc, batch,
                 active, queue, prov, nativeLast, prompted, wokeStopped, wokeLive,
                 crashes, userSends, dbFailures>>

(***************************************************************************)
(* Runtime crash and restart.                                              *)
(***************************************************************************)

\* The runtime process dies at any point and a new one starts.  Committed
\* rows remain; memory and uncommitted bookkeeping are lost.  The provider
\* either keeps running or is interrupted with it.
Crash(providerSurvives) ==
  /\ crashes < MaxCrashes
  /\ crashes' = crashes + 1
  /\ pc' = "idle" /\ batch' = {} /\ active' = "no" /\ queue' = <<>>
  /\ IF providerSurvives \/ prov = "idle"
       THEN UNCHANGED <<prov, nativeLast>>
       ELSE prov' = "idle" /\ nativeLast' = "interrupted"
  /\ UNCHANGED <<msg, wakeAtt, delAtt, paused, kind, dispatching, turnActive, lastTurn, stopReq,
                 recovered, prompted, wokeStopped, wokeLive, userSends, recoveries, dbFailures>>

\* A cold conversation whose provider is still running is observed again by
\* the provider read (BrowserSessions.read, called at browser_wake.py:651).
Reattach ==
  /\ pc = "idle" /\ active = "no" /\ prov = "running"
  /\ active' = "running" /\ turnActive' = TRUE /\ lastTurn' = "running"
  /\ UNCHANGED <<msg, wakeAtt, delAtt, paused, kind, dispatching, stopReq, recovered, pc, batch,
                 queue, prov, nativeLast, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* A durable active flag whose owner exited is reconciled from provider
\* history: _orphaned_turn, browser_wake.py:502-519, and the read at :651.
ReconcileOrphan ==
  /\ pc = "idle" /\ active = "no" /\ queue = <<>>
  /\ prov = "idle" /\ nativeLast \in Terminal
  /\ turnActive \/ lastTurn = "running"
  /\ turnActive' = FALSE /\ lastTurn' = nativeLast
  /\ SettleReceipts(nativeLast)
  /\ IF nativeLast = "completed" THEN UNCHANGED <<paused, kind>>
     ELSE paused' = TRUE /\ kind' = PauseKind(IF stopReq THEN "stop" ELSE "failure")
  /\ UNCHANGED <<wakeAtt, dispatching, stopReq, recovered, pc, batch, active, queue, prov, nativeLast,
                 prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

\* A dispatch that nothing can finish: its process exited, or its own
\* release did not commit.  In the model the worker is idle exactly when no
\* running dispatch holds the row.  Stranded blocks the inbox; Abandoned
\* also covers claims left unsettled after user input lifted the block.
Stranded  == dispatching /\ pc = "idle"
Abandoned == pc = "idle" /\ (dispatching \/ \E m \in Messages : wakeAtt[m] = "claimed")

\* Proposed repair, BrowserInboxWake._release_stranded (not in this revision).  The row
\* records its owner until the dispatch releases it; abandonment needs
\* process-exit proof, or the owner's own knowledge that the dispatch ended.
\* Unsettled claims become uncertain attempts, and a blocked inbox becomes
\* the visible, recoverable pause an in-process uncertain submission gets.
RecoverStranded ==
  /\ ReleaseStranded /\ Abandoned
  /\ LET claimed == {m \in Messages : wakeAtt[m] = "claimed"}
         \* _confirm_delivery(resume_completed=True), browser_wake.py:335-370:
         \* a confirmed receipt settles the attempt; a completed turn lifts the pause.
         confirmed == claimed # {} /\ \A m \in claimed : delAtt[m] = "submitted"
         settled == confirmed /\ lastTurn = "completed" /\ ~turnActive
     IN /\ wakeAtt' = [m \in Messages |-> IF m \in claimed
                                           THEN (IF confirmed THEN "sent" ELSE "failed") ELSE wakeAtt[m]]
        /\ IF claimed = {} \/ ~dispatching \/ settled
             THEN UNCHANGED <<paused, kind>>
             ELSE paused' = TRUE /\ kind' = PauseKind("uncertain")
  /\ dispatching' = FALSE
  /\ UNCHANGED <<msg, delAtt, turnActive, lastTurn, stopReq, recovered, pc, batch, active, queue,
                 prov, nativeLast, prompted, wokeStopped, wokeLive, crashes, userSends, recoveries, dbFailures>>

Worker == WCheck \/ WClaim \/ WPrepare \/ WPrepareFails \/ WSubmit \/ WReserve \/ WRpcAccepted
          \/ WRpcRejected \/ WRpcUncertain(TRUE) \/ WRpcUncertain(FALSE) \/ WComplete
          \/ WFinally \/ WFinallyFails

ProviderEnds == \E s \in Terminal : TurnEnds(s)

Next ==
  \/ Worker \/ Persist \/ Reattach \/ ReconcileOrphan \/ RecoverStranded \/ ProviderEnds
  \/ \E m \in Messages : SendMessage(m)
  \/ HookDeliver
  \/ UserSend \/ UserStop \/ RecoverWake \/ RecoverFailure
  \/ Crash(TRUE) \/ Crash(FALSE)

\* The runtime, the persistence worker and the provider make progress.  The
\* user, supervisors, peers and crashes are under no obligation.
Spec == Init /\ [][Next]_vars
        /\ WF_vars(Worker) /\ WF_vars(Persist) /\ WF_vars(Reattach) /\ WF_vars(ReconcileOrphan)
        /\ WF_vars(RecoverStranded) /\ WF_vars(ProviderEnds)

(***************************************************************************)
(* Properties.                                                             *)
(***************************************************************************)

\* The body of a message is placed in front of the model at most once,
\* whether by a wake prompt or by a hook, across crashes and recoveries.
AtMostOncePrompt == \A m \in Messages : prompted[m] <= 1

\* A wake turn is never submitted while a deliberate Stop holds the inbox.
NoWakeWhileStopped == ~wokeStopped

\* A wake turn is never submitted while the provider is running a turn.
NoWakeIntoLiveTurn == ~wokeLive

\* A wake attempt is "sent" only if the provider was given the message.
SentWasPrompted == \A m \in Messages : wakeAtt[m] = "sent" => prompted[m] >= 1

\* The inbox is never blocked by a dispatch that nothing can finish while
\* showing no pause.  Such a conversation is skipped by every later wake
\* (browser_wake.py:535), is absent from the paused list
\* (thread_inventory.py:14-16) and is refused by both recovery operations
\* (browser_wake.py:382-385 and :461-462).
NoSilentBlock == ~(Stranded /\ ~paused)

\* Every abandoned dispatch is eventually settled: its block is released or
\* made visible, and none of its claims stays "claimed".
AbandonedIsTransient == Abandoned ~> ~Abandoned

\* A queued message never waits forever on a conversation that looks ready:
\* it is eventually claimed or delivered, or the conversation shows a pause.
Waiting(m) == msg[m] = "pending" /\ wakeAtt[m] = "none" /\ delAtt[m] = "none"
NoLostWake == \A m \in Messages : Waiting(m) ~> (~Waiting(m) \/ paused)
=============================================================================
