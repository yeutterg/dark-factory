---------------------------- MODULE DarkFactoryAsIs ----------------------------
(*
  Faithful abstraction of Dark Factory's CURRENT implicit state machines to
  reproduce real bugs found in the codebase via TLC counterexamples:

  1. ClaimPlan sets work_items.status = "running" before approval, allowing
     work_checkout() to succeed pre-approval (dispatch.py:409, external_work.py:231).
  2. ReleaseUnstartedClaim resets job to "ready" without rolling back
     external_submissions.consumed or task_instructions.attempt_id (dispatch.py:469).
  3. An interrupted/failed attempt leaves task_instructions bound to the dead
     attempt_id, permanently stranding the task in "waiting" and blocking accept()
     (tasks.py:331, dispatch.py:437).
  4. release_cancel() does not lock or stop the background release thread, so a
     running stage overwrites "cancelled" back to "released" (release.py:950);
     and a crash after promoteStage="passed" before status="promoted" permanently
     strands the release in "promoting" (release.py:737,751,1000).
*)
EXTENDS Naturals

VARIABLES
    rootStatus,        \* selected, planning, awaiting_approval, approved, running, awaiting_review, interrupted, accepted, failed, cancelled
    approved,          \* BOOLEAN
    jobKind,           \* plan, implement
    jobStatus,         \* blocked, ready, leased, succeeded, failed, interrupted, cancelled
    attId,             \* 0..2
    attStatus,         \* none, leased, running, succeeded, failed, not_started
    extCheckedOut,     \* BOOLEAN
    extSub,            \* none, pending, consumed
    instrState,        \* none, queued, resolved
    instrAttempt,      \* 0..2 (attempt id pinned to instruction)
    relStatus,         \* assembled, promotion_approved, promoting, promoted, released, cancelled, failed
    promoteStage,      \* none, running, passed
    relThreadActive,   \* BOOLEAN
    relWasCancelled    \* BOOLEAN

vars == <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
          extCheckedOut, extSub, instrState, instrAttempt,
          relStatus, promoteStage, relThreadActive, relWasCancelled>>

Init ==
    /\ rootStatus = "selected"
    /\ approved = FALSE
    /\ jobKind = "plan"
    /\ jobStatus = "ready"
    /\ attId = 0
    /\ attStatus = "none"
    /\ extCheckedOut = FALSE
    /\ extSub = "none"
    /\ instrState = "none"
    /\ instrAttempt = 0
    /\ relStatus = "promotion_approved"
    /\ promoteStage = "none"
    /\ relThreadActive = FALSE
    /\ relWasCancelled = FALSE

\* --- Current codebase transitions ---

StartPlanning ==
    /\ rootStatus = "selected"
    /\ rootStatus' = "planning"
    /\ jobKind' = "plan"
    /\ jobStatus' = "ready"
    /\ UNCHANGED <<approved, attId, attStatus, extCheckedOut, extSub,
                   instrState, instrAttempt, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* BUG 1: _claim sets rootStatus = "running" even for plan/critique!
ClaimPlan ==
    /\ rootStatus = "planning"
    /\ jobKind = "plan"
    /\ jobStatus = "ready"
    /\ attId < 2
    /\ rootStatus' = "running"
    /\ jobStatus' = "leased"
    /\ attId' = attId + 1
    /\ attStatus' = "leased"
    /\ UNCHANGED <<approved, jobKind, extCheckedOut, extSub,
                   instrState, instrAttempt, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* BUG 1 trigger: work_checkout only checks rootStatus \in {"approved", "running"}!
ExternalCheckout ==
    /\ rootStatus \in {"approved", "running"}
    /\ ~extCheckedOut
    /\ extCheckedOut' = TRUE
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extSub, instrState, instrAttempt, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

FinishPlanAndApprove ==
    /\ jobKind = "plan"
    /\ jobStatus = "leased"
    /\ attStatus = "leased"
    /\ rootStatus' = "approved"
    /\ approved' = TRUE
    /\ jobKind' = "implement"
    /\ jobStatus' = "ready"
    /\ attStatus' = "succeeded"
    /\ extSub' = "pending"
    /\ UNCHANGED <<attId, extCheckedOut, instrState, instrAttempt,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

AdmitTaskInstruction ==
    /\ approved
    /\ jobKind = "implement"
    /\ instrState = "none"
    /\ instrState' = "queued"
    /\ instrAttempt' = IF attStatus \in {"leased", "running"} THEN attId ELSE 0
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

ClaimImpl ==
    /\ approved
    /\ jobKind = "implement"
    /\ jobStatus = "ready"
    /\ extSub = "pending"
    /\ attId < 2
    /\ rootStatus' = "running"
    /\ jobStatus' = "leased"
    /\ attId' = attId + 1
    /\ attStatus' = "leased"
    /\ extSub' = "consumed"   \* consumed eagerly at claim time!
    /\ instrAttempt' = IF instrState = "queued" /\ instrAttempt = 0 THEN attId + 1 ELSE instrAttempt
    /\ UNCHANGED <<approved, jobKind, extCheckedOut, instrState,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

\* BUG 2 & 3: release_unstarted_claim resets job -> ready, does NOT unconsume extSub or unbind instrAttempt!
ReleaseUnstartedClaim ==
    /\ jobKind = "implement"
    /\ jobStatus = "leased"
    /\ attStatus = "leased"
    /\ jobStatus' = "ready"
    /\ attStatus' = "not_started"
    /\ UNCHANGED <<rootStatus, approved, jobKind, attId, extCheckedOut,
                   extSub, instrState, instrAttempt, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* BUG 3 also happens on attempt failure/interruption: instrAttempt stays pinned to dead attId!
ImplAttemptInterrupted ==
    /\ jobKind = "implement"
    /\ jobStatus = "leased"
    /\ attStatus = "leased"
    /\ jobStatus' = "ready"
    /\ attStatus' = "failed"
    /\ UNCHANGED <<rootStatus, approved, jobKind, attId, extCheckedOut,
                   extSub, instrState, instrAttempt, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* --- Release transitions (BUG 4) ---

StartPromote ==
    /\ relStatus = "promotion_approved"
    /\ ~relThreadActive
    /\ relStatus' = "promoting"
    /\ promoteStage' = "running"
    /\ relThreadActive' = TRUE
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, instrState, instrAttempt, relWasCancelled>>

\* BUG 4a: release_cancel neither acquires lock nor stops relThreadActive!
CancelRelease ==
    /\ relStatus \notin {"released", "cancelled"}
    /\ relStatus' = "cancelled"
    /\ relWasCancelled' = TRUE
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, instrState, instrAttempt,
                   promoteStage, relThreadActive>>

\* Stage finishes in background thread and overwrites status without checking cancelled!
PromoteStagePasses ==
    /\ relThreadActive
    /\ promoteStage = "running"
    /\ promoteStage' = "passed"
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, instrState, instrAttempt,
                   relStatus, relThreadActive, relWasCancelled>>

FinishPromoteOverwrite ==
    /\ relThreadActive
    /\ promoteStage = "passed"
    /\ relStatus' = "released"
    /\ relThreadActive' = FALSE
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, instrState, instrAttempt,
                   promoteStage, relWasCancelled>>

\* BUG 4b: Crash after promoteStage="passed" before relStatus="promoted" -> stranded forever!
CrashDuringPromote ==
    /\ relThreadActive
    /\ promoteStage = "passed"
    /\ relStatus = "promoting"
    /\ relThreadActive' = FALSE
    /\ UNCHANGED <<rootStatus, approved, jobKind, jobStatus, attId, attStatus,
                   extCheckedOut, extSub, instrState, instrAttempt,
                   relStatus, promoteStage, relWasCancelled>>

Next ==
    \/ StartPlanning
    \/ ClaimPlan
    \/ ExternalCheckout
    \/ FinishPlanAndApprove
    \/ AdmitTaskInstruction
    \/ ClaimImpl
    \/ ReleaseUnstartedClaim
    \/ ImplAttemptInterrupted
    \/ StartPromote
    \/ CancelRelease
    \/ PromoteStagePasses
    \/ FinishPromoteOverwrite
    \/ CrashDuringPromote

Spec == Init /\ [][Next]_vars

\* --- Safety invariants that SHOULD hold (and that current code violates!) ---

InvNoPreApprovalCheckout ==
    extCheckedOut => approved

InvNoLostSubmissionOnUnstarted ==
    (jobKind = "implement" /\ jobStatus = "ready" /\ attStatus = "not_started") => (extSub = "pending")

InvNoOrphanedTaskInstruction ==
    (attStatus \in {"failed", "not_started"} /\ instrState = "queued") => (instrAttempt = 0)

InvCancelledReleaseStaysCancelled ==
    relWasCancelled => (relStatus = "cancelled")

InvNoStrandedPromotingRelease ==
    ~(relStatus = "promoting" /\ ~relThreadActive /\ promoteStage = "passed")

=============================================================================
