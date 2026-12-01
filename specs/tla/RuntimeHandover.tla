---------------------------- MODULE RuntimeHandover ----------------------------
(* Blue/green coordinator handover of the desktop runtime.

   Extracted from plugins/agent-coord/scripts/agent_coord/desktop_runtime.py
   (cited as dr:LINE) and runtime_update.py (ru:LINE) at commit cd8fd4c. Three
   processes share update.json, the live SQLite database and its rollback
   snapshot: the source coordinator, the warm-standby candidate, and the
   supervisor that owns both. Requests stand for any admitted operation that
   commits a database write and is acknowledged to its caller.

   Run from specs/tla (each finishes in under a second, below 100 MB):
     everystate -workers 4 RuntimeHandover.tla
         code as written; safety and liveness; expected: no error
     everystate -workers 4 -config RuntimeHandover.mutation.cfg RuntimeHandover.tla
         admission pause removed; expected: invariant violated (exit 12)
     everystate -workers 4 -config RuntimeHandover.durability.cfg RuntimeHandover.tla
     everystate -workers 4 -config RuntimeHandover.durability-commit.cfg RuntimeHandover.tla
     everystate -workers 4 -config RuntimeHandover.durability-restart.cfg RuntimeHandover.tla
         three distinct ways the implementation discards an acknowledged
         write; expected: NoAcknowledgedWriteLost violated (exit 12). Each is
         reproduced in tests/test_model_check_runtime_handover.py.
     everystate -workers 4 -config RuntimeHandover.repaired.cfg RuntimeHandover.tla
         the three repair constants enabled; expected: no error

   Left out: provider transport and projection contents, the loopback edge
   route, explicit versus passive bookkeeping of update.json, legacy unbrokered
   recovery (dr:958-997), Stop during an update, and non-drain blockers
   (dr:1204-1215, dr:1297-1311). A pass covers this model at the configured
   bounds only. *)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Requests,             \* model values; each is one acknowledged database write
    MaxUpdates,           \* handover attempts per behaviour
    MaxCrashes,           \* coordinator kills plus whole-runtime losses
    PauseBeforeCutover,   \* TRUE = code as written (dr:1281). FALSE = mutation.
    RefreshAtCutover,     \* TRUE = clonefile refresh succeeds at cutover (dr:1341-1346)
    QuiescentSnapshot,    \* FALSE = code as written. TRUE = close admission before the snapshot.
    AdmitAfterCommitAck,  \* FALSE = code as written. TRUE = candidate admits only once the supervisor accepts its ack.
    SettleOnRespawn       \* FALSE = code as written. TRUE = a restarted coordinator fails a prepared/trial record.

VARIABLES
    phase,      \* update.json "phase" (ru:14, ru:71-80)
    backup,     \* writes contained in update-backup.sqlite3 (ru:159-182)
    db,         \* writes contained in the live database
    req,        \* request state: new, source, candidate, acked, dropped
    src,        \* source coordinator program counter
    srcPaused,  \* AdmissionGate.paused on the source (dr:363-416)
    cand,       \* candidate coordinator
    sup,        \* supervisor (dr:1742-2057)
    pipe,       \* supervisor request not yet read (dr:745-763, dr:1885-1897)
    review,     \* bootstrap held work for operator review (ru:224-227, dr:630)
    updates,
    crashes

vars == <<phase, backup, db, req, src, srcPaused, cand, sup, pipe, review, updates, crashes>>

Phases == {"none", "prepared", "trial", "draining", "committed", "rolled-back", "failed"}
SrcStates == {"serving", "awaitPrepare", "prepared", "draining", "awaitCommit", "leaving", "down", "crashed"}
CandStates == {"none", "warming", "standby", "activating", "serving", "dead"}
SupStates == {"idle", "preparing", "committing", "rollback", "dead"}

SrcAlive == src \in {"serving", "awaitPrepare", "prepared", "draining", "awaitCommit", "leaving"}
CandAlive == cand \in {"warming", "standby", "activating", "serving"}
SrcAdmitting == SrcAlive /\ ~srcPaused
CandAdmitting == cand = "serving" \/ (cand = "activating" /\ ~AdmitAfterCommitAck)
InFlight(owner) == {r \in Requests : req[r] = owner}
Drop(owner) == [r \in Requests |-> IF req[r] = owner THEN "dropped" ELSE req[r]]

TypeOK ==
    /\ phase \in Phases
    /\ backup \subseteq Requests
    /\ db \subseteq Requests
    /\ req \in [Requests -> {"new", "source", "candidate", "acked", "dropped"}]
    /\ src \in SrcStates
    /\ srcPaused \in BOOLEAN
    /\ cand \in CandStates
    /\ sup \in SupStates
    /\ pipe \in {"none", "prepare", "commit"}
    /\ review \in BOOLEAN
    /\ updates \in 0..MaxUpdates
    /\ crashes \in 0..MaxCrashes

Init ==
    /\ phase = "none" /\ backup = {} /\ db = {}
    /\ req = [r \in Requests |-> "new"]
    /\ src = "serving" /\ srcPaused = FALSE
    /\ cand = "none" /\ sup = "idle" /\ pipe = "none"
    /\ review = FALSE /\ updates = 0 /\ crashes = 0

--------------------------------------------------------------------------------
(* Requests *)

\* AdmissionGate.enter admits while not paused (dr:376-392); every HTTP, CLI,
\* hook and automatic entry point is wrapped (dr:419-433, dr:1068).
AdmitSource(r) ==
    /\ req[r] = "new" /\ SrcAdmitting
    /\ req' = [req EXCEPT ![r] = "source"]
    /\ UNCHANGED <<phase, backup, db, src, srcPaused, cand, sup, pipe, review, updates, crashes>>

\* The committed candidate reopens admission in resume_work (dr:999-1013),
\* called from activate_committed (dr:1015-1031) before it acknowledges.
AdmitCandidate(r) ==
    /\ req[r] = "new" /\ CandAdmitting
    /\ req' = [req EXCEPT ![r] = "candidate"]
    /\ UNCHANGED <<phase, backup, db, src, srcPaused, cand, sup, pipe, review, updates, crashes>>

\* The admitted operation commits its write and returns to the caller.
Complete(r) ==
    /\ \/ req[r] = "source" /\ SrcAlive
       \/ req[r] = "candidate" /\ cand \in {"activating", "serving"}
    /\ db' = db \cup {r}
    /\ req' = [req EXCEPT ![r] = "acked"]
    /\ UNCHANGED <<phase, backup, src, srcPaused, cand, sup, pipe, review, updates, crashes>>

--------------------------------------------------------------------------------
(* Source coordinator: Runtime._execute_blue_green_handover (dr:1199-1375) *)

\* dr:1216 sets upgrading; dr:1243 snapshots the database (ru:159-182, phase
\* "prepared", backup=True); dr:1248 sends prepare_candidate. Admission stays
\* open: the first pause is dr:1281.
StartHandover ==
    /\ src = "serving" /\ sup = "idle" /\ pipe = "none" /\ cand \in {"none", "dead"}
    /\ ~review /\ updates < MaxUpdates
    /\ QuiescentSnapshot => InFlight("source") = {}
    /\ srcPaused' = IF QuiescentSnapshot THEN TRUE ELSE srcPaused
    /\ backup' = db
    /\ phase' = "prepared"
    /\ src' = "awaitPrepare"
    /\ pipe' = "prepare"
    /\ updates' = updates + 1
    /\ UNCHANGED <<db, req, cand, sup, review, crashes>>

\* dr:1281-1291: pause admission after the candidate is warm; record
\* "draining" only when something is still in flight.
PauseAdmission ==
    /\ src = "prepared"
    /\ srcPaused' = IF PauseBeforeCutover THEN TRUE ELSE srcPaused
    /\ phase' = IF InFlight("source") # {} THEN "draining" ELSE phase
    /\ src' = "draining"
    /\ UNCHANGED <<backup, db, req, cand, sup, pipe, review, updates, crashes>>

\* dr:1312-1326: UPDATE_ADMISSION_SECONDS elapsed; abort the candidate
\* (dr:1941-1944), fail the update and reopen the current backend.
DrainTimeout ==
    /\ src = "draining" /\ InFlight("source") # {} /\ sup = "idle"
    /\ cand' = "none"
    /\ phase' = "failed"
    /\ srcPaused' = FALSE
    /\ src' = "serving"
    /\ UNCHANGED <<backup, db, req, sup, pipe, review, updates, crashes>>

\* dr:1330-1349 then dr:1367: nothing in flight; flush, freeze the projection,
\* refresh the snapshot with clonefile when the schema allows, send commit_candidate.
Cutover ==
    /\ src = "draining" /\ sup = "idle"
    /\ PauseBeforeCutover => InFlight("source") = {}
    /\ backup' = IF RefreshAtCutover THEN db ELSE backup
    /\ src' = "awaitCommit"
    /\ pipe' = "commit"
    /\ UNCHANGED <<phase, db, req, srcPaused, cand, sup, review, updates, crashes>>

\* dr:1350-1365: flush or freeze raised; abort the candidate and reopen.
CutoverFails ==
    /\ src = "draining" /\ InFlight("source") = {} /\ sup = "idle"
    /\ cand' = "none"
    /\ phase' = "failed"
    /\ srcPaused' = FALSE
    /\ src' = "serving"
    /\ UNCHANGED <<backup, db, req, sup, pipe, review, updates, crashes>>

\* A rollback verdict ends serve() (dr:1264-1265, dr:1373-1374, dr:1577-1618).
\* Requests still in flight are cut with the listener.
SourceLeaves ==
    /\ src = "leaving"
    /\ src' = "down"
    /\ req' = Drop("source")
    /\ UNCHANGED <<phase, backup, db, srcPaused, cand, sup, pipe, review, updates, crashes>>

--------------------------------------------------------------------------------
(* Supervisor and candidate: supervise (dr:1742-2057), Runtime.serve (dr:1455-1526) *)

\* dr:1898-1907: record phase "trial" and spawn the paused standby.
SupervisorStartsCandidate ==
    /\ sup = "idle" /\ pipe = "prepare"
    /\ pipe' = "none"
    /\ phase' = "trial"
    /\ cand' = "warming"
    /\ sup' = "preparing"
    /\ UNCHANGED <<backup, db, req, src, srcPaused, review, updates, crashes>>

\* dr:1455-1460 the standby reports "prepared"; dr:1930-1932 the supervisor
\* acknowledges. With the source gone the acknowledgement write raises EPIPE,
\* supervise() unwinds (dr:2051-2057) and the standby exits on EOF (dr:1467-1482).
CandidatePrepared ==
    /\ sup = "preparing" /\ cand = "warming"
    /\ IF src = "awaitPrepare"
       THEN /\ cand' = "standby" /\ src' = "prepared" /\ sup' = "idle"
       ELSE /\ cand' = "dead" /\ sup' = "dead" /\ UNCHANGED src
    /\ UNCHANGED <<phase, backup, db, req, srcPaused, pipe, review, updates, crashes>>

\* dr:1908-1912, dr:1933-1940: the standby exits or misses the 30 second
\* deadline; the supervisor answers rollback_required and the source returns
\* "rollback" (dr:1264-1265).
CandidateFailsPreparation ==
    /\ sup = "preparing" /\ cand = "warming"
    /\ cand' = "dead"
    /\ IF src = "awaitPrepare"
       THEN /\ src' = "leaving" /\ sup' = "rollback"
       ELSE /\ sup' = "dead" /\ UNCHANGED src
    /\ UNCHANGED <<phase, backup, db, req, srcPaused, pipe, review, updates, crashes>>

\* dr:1945-1979: durably record "committed" and release the standby.
SupervisorCommits ==
    /\ sup = "idle" /\ pipe = "commit" /\ cand = "standby"
    /\ pipe' = "none"
    /\ phase' = "committed"
    /\ sup' = "committing"
    /\ UNCHANGED <<backup, db, req, src, srcPaused, cand, review, updates, crashes>>

\* dr:1463-1502: the standby reads the commit, loads the projection and runs
\* activate_committed, which reopens admission (dr:1031, dr:1010).
CandidateActivates ==
    /\ sup = "committing" /\ cand = "standby"
    /\ cand' = "activating"
    /\ UNCHANGED <<phase, backup, db, req, src, srcPaused, sup, pipe, review, updates, crashes>>

\* dr:1503-1507 "committed\n"; dr:1984, dr:1997-2011 the supervisor adopts the
\* candidate and tells the source, which retires (dr:1375, dr:1581-1618). With
\* the source gone the write at dr:1997 raises EPIPE and the supervisor exits;
\* the candidate keeps serving.
CandidateAcknowledges ==
    /\ sup = "committing" /\ cand = "activating"
    /\ cand' = "serving"
    /\ IF src = "awaitCommit"
       THEN /\ src' = "down" /\ sup' = "idle"
       ELSE /\ sup' = "dead" /\ UNCHANGED src
    /\ UNCHANGED <<phase, backup, db, req, srcPaused, pipe, review, updates, crashes>>

\* dr:1980-1996: no "committed\n" within 20 seconds; terminate the candidate
\* and order a rollback although update.json already says "committed".
CommitTimeout ==
    /\ sup = "committing" /\ cand \in {"standby", "activating"}
    /\ cand' = "dead"
    /\ req' = Drop("candidate")
    /\ IF src = "awaitCommit"
       THEN /\ src' = "leaving" /\ sup' = "rollback"
       ELSE /\ sup' = "dead" /\ UNCHANGED src
    /\ UNCHANGED <<phase, backup, db, srcPaused, pipe, review, updates, crashes>>

\* perform_rollback_after_source_exit (dr:1810-1850): wait for the source,
\* restore the snapshot over the live database (ru:186-212), then start the
\* previous payload (dr:1853-1879), which reopens admission (dr:1537-1540).
SupervisorRollsBack ==
    /\ sup = "rollback" /\ src \in {"down", "crashed"}
    /\ db' = backup
    /\ phase' = "rolled-back"
    /\ src' = "serving"
    /\ srcPaused' = FALSE
    /\ cand' = "none"
    /\ sup' = "idle"
    /\ UNCHANGED <<backup, req, pipe, review, updates, crashes>>

\* dr:1887-1888, dr:2015-2050, dr:1853-1879: the coordinator exited outside a
\* handover request; discard any standby and start the current payload again.
\* The new coordinator fails only "draining" records (dr:937-947, dr:1535);
\* "prepared" and "trial" stay as they are.
SupervisorRespawns ==
    /\ sup = "idle" /\ src = "crashed" /\ pipe = "none"
    /\ cand' = IF cand \in {"warming", "standby"} THEN "none" ELSE cand
    /\ phase' = IF phase = "draining" \/ (SettleOnRespawn /\ phase \in {"prepared", "trial"})
                THEN "failed" ELSE phase
    /\ src' = "serving"
    /\ srcPaused' = FALSE
    /\ UNCHANGED <<backup, db, req, sup, pipe, review, updates, crashes>>

--------------------------------------------------------------------------------
(* Environment *)

\* The coordinator process is killed (signal, memory pressure, fault).
CrashSource ==
    /\ crashes < MaxCrashes /\ SrcAlive
    /\ src' = "crashed"
    /\ req' = Drop("source")
    /\ crashes' = crashes + 1
    /\ UNCHANGED <<phase, backup, db, srcPaused, cand, sup, pipe, review, updates>>

\* Power loss or reboot: every runtime process ends.
RuntimeLost ==
    /\ crashes < MaxCrashes /\ sup # "dead"
    /\ src' = IF SrcAlive THEN "crashed" ELSE src
    /\ cand' = IF CandAlive THEN "dead" ELSE cand
    /\ sup' = "dead"
    /\ pipe' = "none"
    /\ req' = [r \in Requests |-> IF req[r] \in {"source", "candidate"} THEN "dropped" ELSE req[r]]
    /\ crashes' = crashes + 1
    /\ UNCHANGED <<phase, backup, db, srcPaused, review, updates>>

\* Stop Work and Quit while no handover is running (dr:1149-1166, dr:1619-1629).
StopAndQuit ==
    /\ src = "serving" /\ sup = "idle" /\ pipe = "none" /\ cand \in {"none", "dead"}
    /\ InFlight("source") = {}
    /\ src' = "down"
    /\ sup' = "dead"
    /\ UNCHANGED <<phase, backup, db, req, srcPaused, cand, pipe, review, updates, crashes>>

\* bootstrap (dr:599-655) with the owner lock free runs runtime_update.recover
\* (ru:213-228): "committed" boots the target; "prepared" and "trial" restore
\* the snapshot; any other unfinished phase rolls back and holds for review.
Bootstrap ==
    /\ sup = "dead" /\ ~SrcAlive /\ ~CandAlive
    /\ sup' = "idle"
    /\ pipe' = "none"
    /\ IF phase = "committed"
       THEN /\ cand' = "serving" /\ src' = "down"
            /\ UNCHANGED <<phase, db, srcPaused, review>>
       ELSE /\ cand' = "none" /\ src' = "serving"
            /\ db' = IF phase \in {"prepared", "trial"} THEN backup ELSE db
            /\ phase' = IF phase \in {"prepared", "trial", "draining"} THEN "rolled-back" ELSE phase
            /\ review' = (review \/ phase = "draining")
            /\ srcPaused' = (review \/ phase = "draining")
    /\ UNCHANGED <<backup, req, updates, crashes>>

\* Authenticated maintenance resume (dr:1137-1148).
OperatorResumes ==
    /\ review /\ src = "serving"
    /\ review' = FALSE
    /\ srcPaused' = FALSE
    /\ UNCHANGED <<phase, backup, db, req, src, cand, sup, pipe, updates, crashes>>

--------------------------------------------------------------------------------

System ==
    \/ \E r \in Requests : Complete(r)
    \/ PauseAdmission \/ DrainTimeout \/ Cutover \/ CutoverFails \/ SourceLeaves
    \/ SupervisorStartsCandidate \/ CandidatePrepared \/ CandidateFailsPreparation
    \/ SupervisorCommits \/ CandidateActivates \/ CandidateAcknowledges \/ CommitTimeout
    \/ SupervisorRollsBack \/ SupervisorRespawns \/ Bootstrap

Environment ==
    \/ \E r \in Requests : AdmitSource(r) \/ AdmitCandidate(r)
    \/ StartHandover \/ CrashSource \/ RuntimeLost \/ StopAndQuit \/ OperatorResumes

Next == System \/ Environment

Spec == Init /\ [][Next]_vars /\ WF_vars(System)

--------------------------------------------------------------------------------
(* Properties *)

\* At most one coordinator admits work at any time.
AtMostOneAdmitting == ~(SrcAdmitting /\ CandAdmitting)

\* Once the source has frozen its projection for cutover it holds no admitted
\* operation, so nothing is admitted by a backend that has started retiring.
NothingAdmittedAfterFreeze == src = "awaitCommit" => InFlight("source") = {}

\* A write acknowledged to its caller is in the live database: no rollback,
\* restart or bootstrap discards it.
NoAcknowledgedWriteLost == \A r \in Requests : req[r] = "acked" => r \in db

\* Whatever fails or crashes, the runtime settles with exactly one coordinator
\* admitting work, or with an explicit review hold or a clean Stop: admission
\* is never left closed forever.
Settled ==
    \/ src = "serving" /\ ~srcPaused /\ ~CandAlive
    \/ cand = "serving" /\ ~SrcAlive
    \/ review
    \/ sup = "dead" /\ ~SrcAlive /\ ~CandAlive
EventuallySettled == []<>Settled

================================================================================
