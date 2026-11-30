---------------------------- MODULE ProviderTransport ----------------------------
(***************************************************************************)
(* Provider transport command receipts: one coordinator process, one       *)
(* transport owner, one provider channel.                                  *)
(*                                                                         *)
(* Code modelled (paths relative to plugins/agent-coord/scripts/agent_coord): *)
(*   provider_transport.py      Owner.dispatch/command/_command, Journal   *)
(*   coordinator_projection.py  write_registered, deliver, _record_outcome, *)
(*                              recover_commands, maintain_receipts, _run  *)
(* Line numbers were last confirmed against commit cd8fd4c with the two    *)
(* repairs described at KeepConcurrentFailure and MonotonicRowid applied.  *)
(* Regression tests: tests/test_model_check_provider_transport.py.         *)
(*                                                                         *)
(* Run (in specs/tla):                                                     *)
(*   everystate -workers 4 ProviderTransport.tla                           *)
(*   everystate -workers 4 -config ProviderTransport.<variant>.cfg \       *)
(*              ProviderTransport.tla                                      *)
(* ProviderTransport.cfg and ProviderTransport.zero-retention.cfg must     *)
(* pass (about 7 and 10 million distinct states). The discarded-failure,   *)
(* reused-rowid, unbounded-request-delay and without-exclusion variants    *)
(* must each report the violation named in their file.                     *)
(*                                                                         *)
(* Promises (plain English):                                               *)
(*  AtMostOnce            The bytes of one command identity reach the      *)
(*                        provider pipe at most once, across lost          *)
(*                        acknowledgements, redundant recovery deliveries, *)
(*                        coordinator restarts and receipt retirement.     *)
(*  WrittenIsTrue         The coordinator records "written" only for a     *)
(*                        command whose bytes reached the pipe.            *)
(*  RetainedUntilReconciled  The owner keeps the receipt of a delivered    *)
(*                        command while the coordinator still lists it as  *)
(*                        pending.                                         *)
(*  UncertainStaysForReview  An uncertain outcome is terminal on both      *)
(*                        sides; it is never retired and never replayed.   *)
(*  RowidsAreOrdered      Receipt rowids are unique and never exceed the   *)
(*                        owner's high-water mark.                         *)
(*  EventuallyReconciled  (liveness) every command the coordinator lists   *)
(*                        as pending is eventually given a recorded        *)
(*                        outcome while the coordinator keeps running.     *)
(*                                                                         *)
(* Left out: receipt capacity (MAX_RECEIPTS), open/close and channel       *)
(* state, owner death (a dead owner requires explicit Stop, which clears   *)
(* the coordinator tables: desktop_runtime.py:1721-1729), commands issued  *)
(* inside a projected event (delivered by the worker thread itself), and   *)
(* the ten-second give-up while an outcome reads "writing"                 *)
(* (coordinator_projection.py:990-993; owner work is bounded below that).  *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Cmds,                 \* tracked command identities
    RetainCount,          \* retire_receipts retain_count (production: 2000)
    MaxFiller,            \* other accepted commands; only their rowids matter
    MaxLost,              \* client timeouts (lost request or lost acknowledgement)
    MaxCrash,             \* coordinator restarts
    MaxMaint,             \* receipt maintenance passes
    MaxBatches,           \* retire_receipts calls per pass (code: 4 or 16)
    ExcludePending,       \* TRUE = code: pending identities are excluded from retirement
    MonotonicRowid,       \* TRUE = repaired: rowid = high-water mark + 1.
                          \* FALSE = SQLite default max(rowid)+1, which reuses a
                          \*         rowid after the newest receipt is retired.
    KeepConcurrentFailure,\* TRUE = repaired: a recovery pass keeps the failure
                          \*         flag raised by a delivery that failed while
                          \*         the pass ran.  FALSE = flag overwritten.
    TailCoversInflight    \* TRUE = assumption: a receipt is not retired while a
                          \*         request for its identity is still unprocessed
                          \*         at the owner (the retained tail outlasts it).
                          \* The code does not enforce this. A request waits at
                          \* most WRITE_TIMEOUT (5 s) for the channel lock
                          \* (provider_transport.py:566), and retirement needs
                          \* retain_count (2000) newer receipts plus a
                          \* maintenance pass in that interval. FALSE shows the
                          \* duplicate write that follows when that margin fails.

VARIABLES
    \* coordinator database (survives a coordinator restart)
    local,          \* coordinator_commands.outcome per identity
    \* coordinator process memory
    snd,            \* sender thread per identity: idle, calling, done
    wkPc, wkTodo, wkCur,   \* provider-projection worker thread
    cutoff, excl, batches, \* maintenance pass locals
    deliveryError,  \* CoordinatorProjection.delivery_error is set
    failedSince,    \* a delivery failed since the current recovery pass began
    \* transport owner
    receipt,        \* commands.outcome per identity, "absent" when no row
    rowid,          \* commands.rowid per identity
    filler,         \* rowids of other terminal write receipts
    fillerMade,
    maxRowid,       \* Journal.max_receipt_rowid
    busy,           \* request holding the channel lock after its insert
    wrote,          \* ghost: times the identity's bytes reached the pipe
    \* loopback HTTP
    reqs, resps,
    \* bounds
    lost, crashes, maints

vars == <<local, snd, wkPc, wkTodo, wkCur, cutoff, excl, batches, deliveryError,
          failedSince, receipt, rowid, filler, fillerMade, maxRowid, busy, wrote,
          reqs, resps, lost, crashes, maints>>

Requests  == [id : Cmds, from : {"snd", "wk"}]
Responses == [id : Cmds, from : {"snd", "wk"}, outcome : {"written", "uncertain"}]

Max(S) == IF S = {} THEN 0 ELSE CHOOSE m \in S : \A n \in S : n <= m
Min(S) == CHOOSE m \in S : \A n \in S : m <= n

Existing == {rowid[c] : c \in {x \in Cmds : receipt[x] # "absent"}} \cup filler
NewRowid == IF MonotonicRowid THEN maxRowid + 1 ELSE Max(Existing) + 1
Pending  == {c \in Cmds : local[c] = "pending"}

Init ==
    /\ local = [c \in Cmds |-> "none"]
    /\ snd = [c \in Cmds |-> "idle"]
    /\ wkPc = "loop" /\ wkTodo = {} /\ wkCur = {}
    /\ cutoff = 0 /\ excl = {} /\ batches = 0
    /\ deliveryError = FALSE /\ failedSince = FALSE
    /\ receipt = [c \in Cmds |-> "absent"]
    /\ rowid = [c \in Cmds |-> 0]
    /\ filler = {} /\ fillerMade = 0 /\ maxRowid = 0
    /\ busy = {} /\ wrote = [c \in Cmds |-> 0]
    /\ reqs = {} /\ resps = {}
    /\ lost = 0 /\ crashes = 0 /\ maints = 0

(***************************** sender thread ******************************)

\* write_registered commits the pending row (coordinator_projection.py:865-870)
\* and deliver posts the command (coordinator_projection.py:875-879).
SndRegister(c) ==
    /\ snd[c] = "idle" /\ local[c] = "none"
    /\ local' = [local EXCEPT ![c] = "pending"]
    /\ snd' = [snd EXCEPT ![c] = "calling"]
    /\ reqs' = reqs \cup {[id |-> c, from |-> "snd"]}
    /\ UNCHANGED <<wkPc, wkTodo, wkCur, cutoff, excl, batches, deliveryError, failedSince,
                   receipt, rowid, filler, fillerMade, maxRowid, busy, wrote, resps,
                   lost, crashes, maints>>

\* deliver receives the owner's reply and _record_outcome stores it
\* (coordinator_projection.py:895-903, 939-944).  A reply other than "written"
\* reports a delivery failure (coordinator_projection.py:899-908).
SndReceive(c) ==
    /\ snd[c] = "calling"
    /\ \E r \in resps :
        /\ r.id = c /\ r.from = "snd"
        /\ local' = [local EXCEPT ![c] = r.outcome]
        /\ deliveryError' = (deliveryError \/ r.outcome # "written")
        /\ failedSince' = (failedSince \/ r.outcome # "written")
    /\ resps' = {r \in resps : ~(r.id = c /\ r.from = "snd")}
    /\ snd' = [snd EXCEPT ![c] = "done"]
    /\ UNCHANGED <<wkPc, wkTodo, wkCur, cutoff, excl, batches, receipt, rowid, filler,
                   fillerMade, maxRowid, busy, wrote, reqs, lost, crashes, maints>>

\* Client.call raises after its ten-second timeout or a connection error
\* (provider_transport.py:884-888); deliver reports the failure and re-raises
\* (coordinator_projection.py:890-894).  The row stays pending.  The request
\* either never reached the owner (dropped) or is still queued there.
SndTimeout(c, dropped) ==
    /\ snd[c] = "calling" /\ lost < MaxLost
    /\ lost' = lost + 1
    /\ snd' = [snd EXCEPT ![c] = "done"]
    /\ deliveryError' = TRUE /\ failedSince' = TRUE
    /\ resps' = {r \in resps : ~(r.id = c /\ r.from = "snd")}
    /\ reqs' = IF dropped THEN reqs \ {[id |-> c, from |-> "snd"]} ELSE reqs
    /\ UNCHANGED <<local, wkPc, wkTodo, wkCur, cutoff, excl, batches, receipt, rowid,
                   filler, fillerMade, maxRowid, busy, wrote, crashes, maints>>

(************************* worker thread: recovery ************************)

\* _run starts a pass only while delivery_error is set
\* (coordinator_projection.py:1353-1355); recover_commands reads the pending
\* rows once (coordinator_projection.py:953-964).
WkRecoverRead ==
    /\ wkPc = "loop" /\ deliveryError
    /\ wkPc' = "rec" /\ wkTodo' = Pending
    /\ failedSince' = FALSE
    /\ UNCHANGED <<local, snd, wkCur, cutoff, excl, batches, deliveryError, receipt, rowid,
                   filler, fillerMade, maxRowid, busy, wrote, reqs, resps, lost, crashes,
                   maints>>

\* The "outcome" query (provider_transport.py:543-546) and its use
\* (coordinator_projection.py:981-994): absent -> deliver again with the same
\* identity; writing -> poll; otherwise record the retained outcome.
WkOutcome(c) ==
    /\ wkPc = "rec" /\ c \in wkTodo
    /\ receipt[c] # "writing"
    /\ IF receipt[c] = "absent"
       THEN /\ reqs' = reqs \cup {[id |-> c, from |-> "wk"]}
            /\ wkPc' = "call" /\ wkCur' = {c}
            /\ UNCHANGED <<local, wkTodo>>
       ELSE /\ local' = [local EXCEPT ![c] = receipt[c]]
            /\ wkTodo' = wkTodo \ {c}
            /\ UNCHANGED <<reqs, wkPc, wkCur>>
    /\ UNCHANGED <<snd, cutoff, excl, batches, deliveryError, failedSince, receipt, rowid,
                   filler, fillerMade, maxRowid, busy, wrote, resps, lost, crashes, maints>>

\* The worker's own deliver returns (coordinator_projection.py:982-989).  A
\* reply other than "written" raises out of recover_commands
\* (coordinator_projection.py:899-902), which ends the pass with the flag set.
WkCallReturn ==
    /\ wkPc = "call"
    /\ \E r \in resps :
        /\ r.id \in wkCur /\ r.from = "wk"
        /\ local' = [local EXCEPT ![r.id] = r.outcome]
        /\ IF r.outcome = "written"
           THEN /\ wkPc' = "rec" /\ wkTodo' = wkTodo \ wkCur
                /\ UNCHANGED <<deliveryError, failedSince>>
           ELSE /\ wkPc' = "loop" /\ wkTodo' = {}
                /\ deliveryError' = TRUE /\ failedSince' = TRUE
    /\ resps' = {r \in resps : ~(r.id \in wkCur /\ r.from = "wk")}
    /\ wkCur' = {}
    /\ UNCHANGED <<snd, cutoff, excl, batches, receipt, rowid, filler, fillerMade, maxRowid,
                   busy, wrote, reqs, lost, crashes, maints>>

\* The worker's deliver times out; the exception leaves recover_commands
\* (coordinator_projection.py:890-894) and _run retries one second later.
WkCallTimeout(dropped) ==
    /\ wkPc = "call" /\ lost < MaxLost
    /\ lost' = lost + 1
    /\ wkPc' = "loop" /\ wkTodo' = {} /\ wkCur' = {}
    /\ deliveryError' = TRUE /\ failedSince' = TRUE
    /\ resps' = {r \in resps : ~(r.id \in wkCur /\ r.from = "wk")}
    /\ reqs' = IF dropped THEN {r \in reqs : ~(r.id \in wkCur /\ r.from = "wk")} ELSE reqs
    /\ UNCHANGED <<local, snd, cutoff, excl, batches, receipt, rowid, filler, fillerMade,
                   maxRowid, busy, wrote, crashes, maints>>

\* End of recover_commands (coordinator_projection.py:995-1008): the flag stays
\* set for a retained uncertain row or for a delivery that failed while the
\* pass ran.  Before the repair the pass cleared the flag in the second case.
WkRecoverDone ==
    /\ wkPc = "rec" /\ wkTodo = {}
    /\ wkPc' = "loop"
    /\ deliveryError' = ((\E c \in Cmds : local[c] = "uncertain")
                         \/ (KeepConcurrentFailure /\ failedSince))
    /\ UNCHANGED <<local, snd, wkTodo, wkCur, cutoff, excl, batches, failedSince, receipt,
                   rowid, filler, fillerMade, maxRowid, busy, wrote, reqs, resps, lost,
                   crashes, maints>>

(*********************** worker thread: maintenance ***********************)

\* maintain_receipts reads the owner's high-water mark first
\* (coordinator_projection.py:766-779) ...
WkMaintStatus ==
    /\ wkPc = "loop" /\ maints < MaxMaint
    /\ maints' = maints + 1
    /\ IF Cardinality(Existing) > RetainCount /\ maxRowid > RetainCount
       THEN wkPc' = "m2" /\ cutoff' = maxRowid
       ELSE UNCHANGED <<wkPc, cutoff>>
    /\ UNCHANGED <<local, snd, wkTodo, wkCur, excl, batches, deliveryError, failedSince,
                   receipt, rowid, filler, fillerMade, maxRowid, busy, wrote, reqs, resps,
                   lost, crashes>>

\* ... and its pending identities second (coordinator_projection.py:784-790).
WkMaintPending ==
    /\ wkPc = "m2"
    /\ excl' = IF ExcludePending THEN Pending ELSE {}
    /\ wkPc' = "retire" /\ batches' = 0
    /\ UNCHANGED <<local, snd, wkTodo, wkCur, cutoff, deliveryError, failedSince, receipt,
                   rowid, filler, fillerMade, maxRowid, busy, wrote, reqs, resps, lost,
                   crashes, maints>>

\* One retire_receipts call (provider_transport.py:378-417, limit modelled as
\* one row): terminal write receipts at or below min(up_to_rowid, high-water
\* mark - retain_count), excluded identities skipped, lowest rowid first.  The
\* coordinator repeats while more remain (coordinator_projection.py:793-805).
RetireCut == IF maxRowid >= RetainCount
             THEN (IF cutoff <= maxRowid - RetainCount THEN cutoff ELSE maxRowid - RetainCount)
             ELSE 0
EligibleCmds == {c \in Cmds : /\ receipt[c] = "written" /\ rowid[c] <= RetireCut
                             /\ c \notin excl
                             /\ (TailCoversInflight => ~\E r \in reqs : r.id = c)}
EligibleRows == {rowid[c] : c \in EligibleCmds} \cup {f \in filler : f <= RetireCut}
WkRetire ==
    /\ wkPc = "retire"
    /\ IF EligibleRows = {}
       THEN /\ wkPc' = "loop"
            /\ UNCHANGED <<receipt, filler, batches>>
       ELSE LET row == Min(EligibleRows) IN
            /\ receipt' = [c \in Cmds |-> IF c \in EligibleCmds /\ rowid[c] = row
                                          THEN "absent" ELSE receipt[c]]
            /\ filler' = filler \ {row}
            /\ batches' = batches + 1
            /\ wkPc' = IF Cardinality(EligibleRows) > 1 /\ batches + 1 < MaxBatches
                       THEN "retire" ELSE "loop"
    /\ UNCHANGED <<local, snd, wkTodo, wkCur, cutoff, excl, deliveryError, failedSince,
                   rowid, fillerMade, maxRowid, busy, wrote, reqs, resps, lost, crashes,
                   maints>>

(******************************** owner ***********************************)

\* Owner.dispatch takes the channel lock (provider_transport.py:558-569), then
\* Owner.command looks the identity up under the journal lock: an existing
\* row answers with its outcome, otherwise a "writing" row is inserted at
\* the high-water mark plus one (provider_transport.py:585-606).
OwnerAccept(r) ==
    /\ r \in reqs /\ busy = {}
    /\ reqs' = reqs \ {r}
    /\ IF receipt[r.id] # "absent"
       THEN /\ resps' = resps \cup {[id |-> r.id, from |-> r.from, outcome |-> receipt[r.id]]}
            /\ UNCHANGED <<receipt, rowid, maxRowid, busy>>
       ELSE /\ receipt' = [receipt EXCEPT ![r.id] = "writing"]
            /\ rowid' = [rowid EXCEPT ![r.id] = NewRowid]
            /\ maxRowid' = IF NewRowid > maxRowid THEN NewRowid ELSE maxRowid
            /\ busy' = {r}
            /\ UNCHANGED resps
    /\ UNCHANGED <<local, snd, wkPc, wkTodo, wkCur, cutoff, excl, batches, deliveryError,
                   failedSince, filler, fillerMade, wrote, lost, crashes, maints>>

Waiting(r) == IF r.from = "snd" THEN snd[r.id] = "calling"
              ELSE wkPc = "call" /\ r.id \in wkCur

\* Owner._command writes the frame (provider_transport.py:669-699) and
\* Owner.command stores "written" (provider_transport.py:616-619), or stores
\* "uncertain" after an interrupted write whose bytes may or may not have
\* reached the pipe (provider_transport.py:609-615, 693-698).
OwnerFinish(outcome, delivered) ==
    /\ \E r \in busy :
        /\ receipt' = [receipt EXCEPT ![r.id] = outcome]
        /\ wrote' = [wrote EXCEPT ![r.id] = @ + (IF delivered THEN 1 ELSE 0)]
        /\ resps' = IF Waiting(r)
                    THEN resps \cup {[id |-> r.id, from |-> r.from, outcome |-> outcome]}
                    ELSE resps
    /\ busy' = {}
    /\ UNCHANGED <<local, snd, wkPc, wkTodo, wkCur, cutoff, excl, batches, deliveryError,
                   failedSince, rowid, filler, fillerMade, maxRowid, reqs, lost, crashes,
                   maints>>

\* Any other accepted write command; it only consumes a rowid.
OwnerFiller ==
    /\ fillerMade < MaxFiller
    /\ fillerMade' = fillerMade + 1
    /\ filler' = filler \cup {NewRowid}
    /\ maxRowid' = IF NewRowid > maxRowid THEN NewRowid ELSE maxRowid
    /\ UNCHANGED <<local, snd, wkPc, wkTodo, wkCur, cutoff, excl, batches, deliveryError,
                   failedSince, receipt, rowid, busy, wrote, reqs, resps, lost, crashes,
                   maints>>

(************************** coordinator restart ***************************)

\* The coordinator process ends; its replacement claims the journal under a
\* new identity (desktop_runtime.py:1392, provider_transport.py:286-297), so
\* unaccepted requests of the old epoch are fenced
\* (provider_transport.py:522, 586).  CoordinatorProjection.start recovers
\* every pending row before the worker runs (coordinator_projection.py:1325-1329).
Crash ==
    /\ crashes < MaxCrash
    /\ crashes' = crashes + 1
    /\ snd' = [c \in Cmds |-> IF snd[c] = "calling" THEN "done" ELSE snd[c]]
    /\ wkPc' = "rec" /\ wkTodo' = Pending /\ wkCur' = {}
    /\ cutoff' = 0 /\ excl' = {} /\ batches' = 0
    /\ deliveryError' = FALSE /\ failedSince' = FALSE
    /\ reqs' = {} /\ resps' = {}
    /\ UNCHANGED <<local, receipt, rowid, filler, fillerMade, maxRowid, busy, wrote, lost,
                   maints>>

Next ==
    \/ \E c \in Cmds : SndRegister(c) \/ SndReceive(c) \/ WkOutcome(c)
    \/ \E c \in Cmds, d \in BOOLEAN : SndTimeout(c, d)
    \/ \E d \in BOOLEAN : WkCallTimeout(d)
    \/ WkRecoverRead \/ WkCallReturn \/ WkRecoverDone
    \/ WkMaintStatus \/ WkMaintPending \/ WkRetire
    \/ \E r \in Requests : OwnerAccept(r)
    \/ OwnerFinish("written", TRUE)
    \/ \E d \in BOOLEAN : OwnerFinish("uncertain", d)
    \/ OwnerFiller
    \/ Crash

\* Threads and the owner keep running; timeouts, restarts, new commands and
\* maintenance passes are not obliged to happen.
Fairness ==
    /\ \A c \in Cmds : WF_vars(SndReceive(c)) /\ WF_vars(WkOutcome(c))
    /\ WF_vars(WkRecoverRead) /\ WF_vars(WkCallReturn) /\ WF_vars(WkRecoverDone)
    /\ WF_vars(WkMaintPending) /\ WF_vars(WkRetire)
    /\ \A r \in Requests : WF_vars(OwnerAccept(r))
    /\ WF_vars(OwnerFinish("written", TRUE) \/ \E d \in BOOLEAN : OwnerFinish("uncertain", d))

Spec == Init /\ [][Next]_vars /\ Fairness

(****************************** properties ********************************)

TypeOK ==
    /\ local \in [Cmds -> {"none", "pending", "written", "uncertain"}]
    /\ snd \in [Cmds -> {"idle", "calling", "done"}]
    /\ wkPc \in {"loop", "rec", "call", "m2", "retire"}
    /\ wkTodo \subseteq Cmds /\ wkCur \subseteq Cmds /\ Cardinality(wkCur) <= 1
    /\ cutoff \in Nat /\ excl \subseteq Cmds /\ batches \in Nat
    /\ deliveryError \in BOOLEAN /\ failedSince \in BOOLEAN
    /\ receipt \in [Cmds -> {"absent", "writing", "written", "uncertain"}]
    /\ rowid \in [Cmds -> Nat] /\ filler \subseteq Nat /\ maxRowid \in Nat
    /\ busy \subseteq Requests /\ Cardinality(busy) <= 1
    /\ wrote \in [Cmds -> Nat]
    /\ reqs \subseteq Requests /\ resps \subseteq Responses

AtMostOnce == \A c \in Cmds : wrote[c] <= 1

WrittenIsTrue == \A c \in Cmds : local[c] = "written" => wrote[c] >= 1

RetainedUntilReconciled ==
    \A c \in Cmds : (local[c] = "pending" /\ wrote[c] >= 1) => receipt[c] # "absent"

UncertainStaysForReview == \A c \in Cmds : local[c] = "uncertain" => receipt[c] = "uncertain"

RowidsAreOrdered ==
    /\ \A n \in Existing : n <= maxRowid
    /\ \A c, d \in Cmds :
        (c # d /\ receipt[c] # "absent" /\ receipt[d] # "absent") => rowid[c] # rowid[d]
    /\ \A c \in Cmds : receipt[c] # "absent" => rowid[c] \notin filler

EventuallyReconciled == \A c \in Cmds : (local[c] = "pending") ~> (local[c] # "pending")
=============================================================================
