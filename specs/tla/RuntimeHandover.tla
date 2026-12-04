---------------------------- MODULE RuntimeHandover ----------------------------
(* Database ownership during supervised backend replacement. dr refers to
   plugins/agent-coord/scripts/agent_coord/desktop_runtime.py; ru refers to
   runtime_update.py in the same directory. A request represents a database
   write acknowledged through the coordinator's admission gate. Snapshot I/O,
   durable phase writes and idempotent restore are logical steps: a process
   interrupted during restore repeats it before admitting work. Schema tracks
   a candidate migration relative to the last committed payload. The transport,
   external providers, legacy wire formats and filesystem internals are outside
   this model. Safety mutations are selected independently by the .cfg files. *)
EXTENDS Naturals

CONSTANTS Requests, MaxUpdates, MaxCrashes, PauseBeforeCutover,
          QuiescentSnapshot, CommitIsFinal, SettleOnRespawn
VARIABLES src, cand, sup, phase, db, backup, req, trialSchema, review, updates, crashes
vars == <<src, cand, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>

Terminal == {"none", "committed", "failed", "rolled-back"}
Restorable == {"prepared", "trial", "rolling-back"}
SrcAdmitting == ~review /\ (src \in {"serving", "warming"}
                            \/ (~PauseBeforeCutover /\ src \in {"draining", "frozen"}))
CandAdmitting == cand \in {"admitting", "receipted"}
InFlight(who) == {r \in Requests : req[r] = who}
Replace(old, new) == [r \in Requests |-> IF req[r] = old THEN new ELSE req[r]]
DropAll == [r \in Requests |-> IF req[r] \in {"source", "candidate"} THEN "dropped" ELSE req[r]]

TypeOK ==
    /\ src \in {"serving", "warming", "draining", "frozen", "down"}
    /\ cand \in {"none", "trial", "ready", "released", "admitting", "receipted", "restarting"}
    /\ sup \in {"running", "rollback", "stop-requested", "stopped", "down"}
    /\ phase \in Terminal \cup Restorable \cup {"accepted", "draining"}
    /\ db \subseteq Requests /\ backup \subseteq Requests
    /\ req \in [Requests -> {"new", "source", "candidate", "acked", "dropped"}]
    /\ trialSchema \in BOOLEAN /\ review \in BOOLEAN
    /\ updates \in 0..MaxUpdates /\ crashes \in 0..MaxCrashes

Init ==
    /\ src = "serving" /\ cand = "none" /\ sup = "running" /\ phase = "none"
    /\ db = {} /\ backup = {} /\ req = [r \in Requests |-> "new"]
    /\ trialSchema = FALSE /\ review = FALSE /\ updates = 0 /\ crashes = 0

\* dr:364-434 admission token, held through completion of the operation.
Admit(r, who) ==
    /\ req[r] = "new"
    /\ IF who = "source" THEN SrcAdmitting ELSE CandAdmitting
    /\ req' = [req EXCEPT ![r] = who]
    /\ UNCHANGED <<src, cand, sup, phase, db, backup, trialSchema, review, updates, crashes>>
Complete(r) ==
    /\ req[r] \in {"source", "candidate"}
    /\ db' = db \cup {r} /\ req' = [req EXCEPT ![r] = "acked"]
    /\ UNCHANGED <<src, cand, sup, phase, backup, trialSchema, review, updates, crashes>>

\* dr:1226-1264 validates and preloads while still admitting.
\* runtime_preload.py:12-31 imports the candidate and waits before running its entry point.
StartHandover ==
    /\ src = "serving" /\ cand = "none" /\ sup = "running"
    /\ phase \in Terminal /\ ~review /\ updates < MaxUpdates
    /\ src' = "warming" /\ phase' = "accepted" /\ updates' = updates + 1
    /\ backup' = IF QuiescentSnapshot THEN backup ELSE db
    /\ UNCHANGED <<cand, sup, db, req, trialSchema, review, crashes>>

\* dr:1266-1314 closes admission, waits for pre-existing tokens to leave.
PauseAdmission ==
    /\ src = "warming" /\ src' = "draining"
    /\ phase' = IF InFlight("source") # {} THEN "draining" ELSE phase
    /\ UNCHANGED <<cand, sup, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1230-1252, 1297-1312, 1329-1345: failure before candidate database access.
AbortPreparation ==
    /\ src \in {"warming", "draining"} /\ src' = "serving" /\ phase' = "failed"
    /\ UNCHANGED <<cand, sup, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1320-1328 flushes and freezes, then ru:144-166 publishes the backup
\* and phase="prepared". A failed or interrupted copy cannot start the trial.
TakeSnapshot ==
    /\ src = "draining" /\ (PauseBeforeCutover => InFlight("source") = {})
    /\ src' = "frozen" /\ phase' = "prepared"
    /\ backup' = IF QuiescentSnapshot THEN db ELSE backup
    /\ UNCHANGED <<cand, sup, db, req, trialSchema, review, updates, crashes>>

\* dr:1965-1987 journals trial before allowing the candidate entry point to run.
StartTrial ==
    /\ src = "frozen" /\ cand = "none" /\ phase = "prepared"
    /\ cand' = "trial" /\ phase' = "trial"
    /\ UNCHANGED <<src, sup, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:1386-1391 opens the store and runs schema initialization on the live DB.
Migrate ==
    /\ cand = "trial" /\ ~trialSchema /\ trialSchema' = TRUE
    /\ UNCHANGED <<src, cand, sup, phase, db, backup, req, review, updates, crashes>>
\* dr:1472-1480 loads the frozen projection before acknowledging readiness.
CandidatePrepared ==
    /\ cand = "trial" /\ cand' = "ready"
    /\ UNCHANGED <<src, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1986-1991, 1999-2019, 2081-2090. Readiness failure, deadline or pre-commit
\* cancellation: supervise terminates the trial and waits for source exit.
FailTrial ==
    /\ cand \in {"trial", "ready"}
    /\ src' = "down" /\ cand' = "none" /\ sup' = "rollback" /\ req' = DropAll
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates, crashes>>

\* dr:1998-2033. Supervisor accepted prepared, records its decision under
\* update-control.lock and releases the candidate. Schema is now committed.
AcceptCommit ==
    /\ src = "frozen" /\ cand = "ready" /\ phase = "trial"
    /\ phase' = "committed" /\ cand' = "released" /\ trialSchema' = FALSE
    /\ UNCHANGED <<src, sup, db, backup, req, review, updates, crashes>>
\* dr:1481-1517, 1023-1044: read release, verify durable decision, open gate.
Activate ==
    /\ cand = "released" /\ cand' = "admitting"
    /\ UNCHANGED <<src, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:1518-1521, 2035-2039: the candidate confirms activation.
ActivationReceipt ==
    /\ cand = "admitting" /\ cand' = "receipted"
    /\ UNCHANGED <<src, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:2052-2077: after the source exits, check its Stop marker before adopting
\* the target as the source of the next update.
FinishCommit ==
    /\ sup = "running" /\ cand = "receipted" /\ cand' = "none" /\ src' = "serving"
    /\ req' = Replace("candidate", "source")
    /\ UNCHANGED <<sup, phase, db, backup, trialSchema, review, updates, crashes>>
\* dr:2034-2052, 2072-2077, 1901-1930. Missing activation receipt: terminate the candidate. Only
\* the committed payload may respawn. The old protocol restored here.
CommitTimeout ==
    /\ sup = "running" /\ cand \in {"released", "admitting"} /\ src' = "down" /\ req' = DropAll
    /\ IF CommitIsFinal
       THEN /\ cand' = "restarting" /\ sup' = "running"
       ELSE /\ cand' = "none" /\ sup' = "rollback"
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates, crashes>>
RestartCommitted ==
    /\ cand = "restarting" /\ src' = "serving" /\ cand' = "none"
    /\ UNCHANGED <<sup, phase, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1157-1174, ru:71-85: Stop at the retiring source is durable. Its
\* request can arrive before activation or after the supervisor gets the receipt.
RequestCommittedStop ==
    /\ sup = "running" /\ phase = "committed" /\ src = "frozen"
    /\ cand \in {"released", "admitting", "receipted"} /\ sup' = "stop-requested"
    /\ UNCHANGED <<src, cand, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:2040-2071, runtime_committed_stop.py:12-32: retire both processes,
\* stop transport and clear its projection using the committed schema.
HonorCommittedStop ==
    /\ sup = "stop-requested" /\ sup' = "stopped" /\ src' = "down"
    /\ cand' = "none" /\ req' = DropAll
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates, crashes>>

\* dr:1844-1856, 1866-1898, ru:169-194. Both processes have stopped. A crash in
\* "rolling-back" re-enters restore on bootstrap (ru:203-208).
BeginRestore ==
    /\ sup = "rollback" /\ phase # "rolling-back" /\ phase' = "rolling-back"
    /\ UNCHANGED <<src, cand, sup, db, backup, req, trialSchema, review, updates, crashes>>
Restore ==
    /\ sup = "rollback" /\ phase = "rolling-back"
    /\ sup' = "running" /\ phase' = "rolled-back" /\ src' = "serving"
    /\ db' = backup /\ trialSchema' = FALSE
    /\ UNCHANGED <<cand, backup, req, review, updates, crashes>>

\* Process fault. The supervisor discards any uncommitted standby on EOF.
CrashSource ==
    /\ src # "down" /\ crashes < MaxCrashes
    /\ src' = "down" /\ req' = Replace("source", "dropped") /\ crashes' = crashes + 1
    /\ UNCHANGED <<cand, sup, phase, db, backup, trialSchema, review, updates>>
\* dr:2081-2119: standby and source are gone before recover, and recover
\* finishes before the new coordinator can enter serve.
Respawn ==
    /\ src = "down" /\ sup = "running" /\ cand \in {"none", "trial", "ready"}
    /\ cand' = "none"
    /\ IF SettleOnRespawn /\ phase \in Restorable
       THEN /\ sup' = "rollback" /\ UNCHANGED <<src, phase>>
       ELSE /\ sup' = "running" /\ src' = "serving"
            /\ phase' = IF phase \in {"accepted", "draining"} THEN "failed" ELSE phase
    /\ UNCHANGED <<db, backup, req, trialSchema, review, updates, crashes>>

RuntimeLost ==
    /\ sup \notin {"down", "stopped"} /\ crashes < MaxCrashes
    /\ src' = "down" /\ cand' = "none" /\ sup' = "down"
    /\ req' = DropAll /\ crashes' = crashes + 1
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates>>
\* dr:1157-1174, 1631-1646. Explicit stop outside an update.
StopAndQuit ==
    /\ src = "serving" /\ InFlight("source") = {}
    /\ src' = "down" /\ sup' = "stopped"
    /\ UNCHANGED <<cand, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:628-632, ru:197-212. Bootstrap holds the exclusive owner reservation.
Bootstrap ==
    /\ sup \in {"down", "stopped"}
    /\ IF phase \in Restorable
       THEN /\ sup' = "rollback" /\ UNCHANGED <<src, phase, review>>
       ELSE /\ sup' = "running" /\ src' = "serving"
            /\ phase' = IF phase \in Terminal THEN phase ELSE "rolled-back"
            /\ review' = (review \/ phase \notin Terminal)
    /\ UNCHANGED <<cand, db, backup, req, trialSchema, updates, crashes>>
OperatorResumes ==
    /\ src = "serving" /\ review /\ review' = FALSE
    /\ UNCHANGED <<src, cand, sup, phase, db, backup, req, trialSchema, updates, crashes>>

System ==
    \/ \E r \in Requests : Complete(r)
    \/ PauseAdmission \/ AbortPreparation \/ TakeSnapshot \/ StartTrial \/ Migrate
    \/ CandidatePrepared \/ FailTrial \/ AcceptCommit \/ Activate \/ ActivationReceipt \/ FinishCommit
    \/ CommitTimeout \/ RestartCommitted \/ BeginRestore \/ Restore \/ Respawn \/ HonorCommittedStop
Environment ==
    \/ \E r \in Requests, who \in {"source", "candidate"} : Admit(r, who)
    \/ StartHandover \/ CrashSource \/ RuntimeLost \/ StopAndQuit \/ RequestCommittedStop \/ Bootstrap \/ OperatorResumes
Spec == Init /\ [][System \/ Environment]_vars /\ WF_vars(System)

AtMostOneAdmitting == ~(SrcAdmitting /\ CandAdmitting)
NothingAdmittedAfterFreeze == src = "frozen" => InFlight("source") = {}
NoAcknowledgedWriteLost == \A r \in Requests : req[r] = "acked" => r \in db
PreviousSchemaRestored == SrcAdmitting => ~trialSchema
EventuallySettled ==
    /\ []<>(src = "serving" \/ sup \in {"down", "stopped"})
    /\ (sup = "stop-requested" ~> sup \in {"stopped", "down"})

=============================================================================
