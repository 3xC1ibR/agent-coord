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
CandAdmitting == cand = "admitting"
InFlight(who) == {r \in Requests : req[r] = who}
Replace(old, new) == [r \in Requests |-> IF req[r] = old THEN new ELSE req[r]]
DropAll == [r \in Requests |-> IF req[r] \in {"source", "candidate"} THEN "dropped" ELSE req[r]]

TypeOK ==
    /\ src \in {"serving", "warming", "draining", "frozen", "down"}
    /\ cand \in {"none", "trial", "ready", "released", "admitting", "restarting"}
    /\ sup \in {"running", "rollback", "down"}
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

\* dr:1219-1250 validates and preloads while still admitting.
\* runtime_preload.py:12-31 imports the candidate and waits before running its entry point.
StartHandover ==
    /\ src = "serving" /\ cand = "none" /\ sup = "running"
    /\ phase \in Terminal /\ ~review /\ updates < MaxUpdates
    /\ src' = "warming" /\ phase' = "accepted" /\ updates' = updates + 1
    /\ backup' = IF QuiescentSnapshot THEN backup ELSE db
    /\ UNCHANGED <<cand, sup, db, req, trialSchema, review, crashes>>

\* dr:1254-1303 closes admission, waits for pre-existing tokens to leave.
PauseAdmission ==
    /\ src = "warming" /\ src' = "draining"
    /\ phase' = IF InFlight("source") # {} THEN "draining" ELSE phase
    /\ UNCHANGED <<cand, sup, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1227-1237, 1283-1298, 1315-1331: failure before candidate database access.
AbortPreparation ==
    /\ src \in {"warming", "draining"} /\ src' = "serving" /\ phase' = "failed"
    /\ UNCHANGED <<cand, sup, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1308-1316 flushes and freezes, then ru:141-163 publishes the backup
\* and phase="prepared". A failed or interrupted copy cannot start the trial.
TakeSnapshot ==
    /\ src = "draining" /\ (PauseBeforeCutover => InFlight("source") = {})
    /\ src' = "frozen" /\ phase' = "prepared"
    /\ backup' = IF QuiescentSnapshot THEN db ELSE backup
    /\ UNCHANGED <<cand, sup, db, req, trialSchema, review, updates, crashes>>

\* dr:1936-1957 journals trial before allowing the candidate entry point to run.
StartTrial ==
    /\ src = "frozen" /\ cand = "none" /\ phase = "prepared"
    /\ cand' = "trial" /\ phase' = "trial"
    /\ UNCHANGED <<src, sup, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:1374-1379 opens the store and runs schema initialization on the live DB.
Migrate ==
    /\ cand = "trial" /\ ~trialSchema /\ trialSchema' = TRUE
    /\ UNCHANGED <<src, cand, sup, phase, db, backup, req, review, updates, crashes>>
\* dr:1460-1468 loads the frozen projection before acknowledging readiness.
CandidatePrepared ==
    /\ cand = "trial" /\ cand' = "ready"
    /\ UNCHANGED <<src, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1957-1963, 1967-1987, 2037-2042. Readiness failure, deadline or pre-commit
\* cancellation: supervise terminates the trial and waits for source exit.
FailTrial ==
    /\ cand \in {"trial", "ready"}
    /\ src' = "down" /\ cand' = "none" /\ sup' = "rollback" /\ req' = DropAll
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates, crashes>>

\* dr:1974-2003. Supervisor accepted prepared, records its decision under
\* update-control.lock and releases the candidate. Schema is now committed.
AcceptCommit ==
    /\ src = "frozen" /\ cand = "ready" /\ phase = "trial"
    /\ phase' = "committed" /\ cand' = "released" /\ trialSchema' = FALSE
    /\ UNCHANGED <<src, sup, db, backup, req, review, updates, crashes>>
\* dr:1469-1505, 1016-1037: read release, verify durable decision, open gate.
Activate ==
    /\ cand = "released" /\ cand' = "admitting"
    /\ UNCHANGED <<src, sup, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:1506-1509, 2005-2034. The activation receipt retires the old source.
\* Relabel the adopted candidate as the source of the next update.
FinishCommit ==
    /\ cand = "admitting" /\ cand' = "none" /\ src' = "serving"
    /\ req' = Replace("candidate", "source")
    /\ UNCHANGED <<sup, phase, db, backup, trialSchema, review, updates, crashes>>
\* dr:2005-2036, 1870-1899. Missing activation receipt: terminate the candidate. Only
\* the committed payload may respawn. The old protocol restored here.
CommitTimeout ==
    /\ cand \in {"released", "admitting"} /\ src' = "down" /\ req' = DropAll
    /\ IF CommitIsFinal
       THEN /\ cand' = "restarting" /\ sup' = "running"
       ELSE /\ cand' = "none" /\ sup' = "rollback"
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates, crashes>>
RestartCommitted ==
    /\ cand = "restarting" /\ src' = "serving" /\ cand' = "none"
    /\ UNCHANGED <<sup, phase, db, backup, req, trialSchema, review, updates, crashes>>

\* dr:1827-1870, ru:166-191. Both processes have stopped. A crash in
\* "rolling-back" re-enters restore on bootstrap (ru:200-205).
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
\* dr:2039-2077: standby and source are gone before recover, and recover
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
    /\ sup # "down" /\ crashes < MaxCrashes
    /\ src' = "down" /\ cand' = "none" /\ sup' = "down"
    /\ req' = DropAll /\ crashes' = crashes + 1
    /\ UNCHANGED <<phase, db, backup, trialSchema, review, updates>>
\* dr:1150-1168, 1617-1631. Explicit stop outside an update.
StopAndQuit ==
    /\ src = "serving" /\ InFlight("source") = {}
    /\ src' = "down" /\ sup' = "down"
    /\ UNCHANGED <<cand, phase, db, backup, req, trialSchema, review, updates, crashes>>
\* dr:628-632, ru:194-209. Bootstrap holds the exclusive owner reservation.
Bootstrap ==
    /\ sup = "down"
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
    \/ CandidatePrepared \/ FailTrial \/ AcceptCommit \/ Activate \/ FinishCommit
    \/ CommitTimeout \/ RestartCommitted \/ BeginRestore \/ Restore \/ Respawn \/ Bootstrap
Environment ==
    \/ \E r \in Requests, who \in {"source", "candidate"} : Admit(r, who)
    \/ StartHandover \/ CrashSource \/ RuntimeLost \/ StopAndQuit \/ OperatorResumes
Spec == Init /\ [][System \/ Environment]_vars /\ WF_vars(System)

AtMostOneAdmitting == ~(SrcAdmitting /\ CandAdmitting)
NothingAdmittedAfterFreeze == src = "frozen" => InFlight("source") = {}
NoAcknowledgedWriteLost == \A r \in Requests : req[r] = "acked" => r \in db
PreviousSchemaRestored == SrcAdmitting => ~trialSchema
EventuallySettled == []<>(src = "serving" \/ sup = "down")

=============================================================================
