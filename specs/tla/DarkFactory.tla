------------------------------ MODULE DarkFactory ------------------------------
(*
  Explicit, unified TLA+ state-machine specification for Dark Factory's
  simplified and hardened execution, intervention, remediation, cleanup,
  budget, and release lifecycle.

  Key simplifications & invariants enforced by this specification:
  1. Planning & critique execute while rootStatus = "planning" (never "running");
     external checkout/submit strictly require approved = TRUE.
  2. External submissions transition pending -> claimed -> consumed; an
     unstarted claim rollback (ReleaseUnstartedClaim) atomically restores
     claimed -> pending, intervention delivered -> pending, and unbinds
     task instructions back to (queued, instrAttempt = 0).
  3. Any attempt failure/interruption/cancellation atomically unbinds active
     task_instructions back to (queued, instrAttempt = 0) so accept() can
     never be permanently blocked by a dead attempt.
  4. Interventions are rejected on ALL terminal roots (including failed).
  5. Cancellation updates rootStatus, packetStatus, active remediation pass,
     and pending interruptions atomically in one transaction.
  6. Archive-before-delete: cleanupStatus becomes "cleaned" or "archive_pruned"
     only after archived = TRUE (or root terminal + retention elapsed).
  7. Releases hold a single-owner transition lock, check cancellation before
     committing any stage outcome, and recover promoting + promoteStage="passed"
     cleanly to "promoted" on restart.
*)
EXTENDS Naturals

CONSTANTS
    MaxAttempts,      \* e.g. 3
    MaxRemediation,   \* e.g. 1
    BudgetCeiling,    \* e.g. 3
    AttemptCost       \* e.g. 1

VARIABLES
    rootStatus,        \* selected, planning, awaiting_approval, approved, running, awaiting_review, interrupted, accepted, failed, cancelled, rejected
    packetStatus,      \* mirrors rootStatus atomically
    approved,          \* BOOLEAN
    jobKind,           \* plan, implement, remediate
    jobStatus,         \* blocked, ready, leased, cancelling, succeeded, failed, interrupted, cancelled
    attId,             \* 0..MaxAttempts
    attStatus,         \* none, leased, running, cancelling, succeeded, failed, cancelled, not_started
    archived,          \* BOOLEAN (current/last attempt archive verified)
    cleanupStatus,     \* none, archived, cleaned, archive_failed, archive_pruned
    spent,             \* 0..BudgetCeiling
    reserved,          \* 0..BudgetCeiling
    extMode,           \* BOOLEAN (external vs factory execution_mode)
    extCheckedOut,     \* BOOLEAN
    extSub,            \* none, pending, claimed, consumed
    hasResumeArchive,  \* BOOLEAN (interrupted attempt archived workspace for resume)
    instrState,        \* none, queued, delivered, resolved
    instrAttempt,      \* 0..MaxAttempts
    intvState,         \* none, pending, delivered
    remCount,          \* 0..MaxRemediation
    remStatus,         \* none, pending, verifying, succeeded, failed, cancelled
    relStatus,         \* promotion_approved, promoting, promoted, released, failed, cancelled
    promoteStage,      \* none, running, passed, failed
    relThreadActive,   \* BOOLEAN
    relWasCancelled    \* BOOLEAN

vars == <<rootStatus, packetStatus, approved, jobKind, jobStatus, attId,
          attStatus, archived, cleanupStatus, spent, reserved, extMode,
          extCheckedOut, extSub, hasResumeArchive, instrState, instrAttempt,
          intvState, remCount, remStatus, relStatus, promoteStage,
          relThreadActive, relWasCancelled>>

TerminalRoots == {"accepted", "failed", "cancelled", "rejected"}
ActiveAttempts == {"leased", "running", "cancelling"}

TypeOK ==
    /\ rootStatus \in {"selected", "planning", "awaiting_approval", "approved",
                       "running", "awaiting_review", "interrupted",
                       "accepted", "failed", "cancelled", "rejected"}
    /\ packetStatus \in {"selected", "planning", "awaiting_approval", "approved",
                         "running", "awaiting_review", "interrupted",
                         "accepted", "failed", "cancelled", "rejected"}
    /\ approved \in BOOLEAN
    /\ jobKind \in {"plan", "implement", "remediate"}
    /\ jobStatus \in {"blocked", "ready", "leased", "cancelling",
                      "succeeded", "failed", "interrupted", "cancelled"}
    /\ attId \in 0..MaxAttempts
    /\ attStatus \in {"none", "leased", "running", "cancelling",
                      "succeeded", "failed", "cancelled", "not_started"}
    /\ archived \in BOOLEAN
    /\ cleanupStatus \in {"none", "archived", "cleaned", "archive_failed", "archive_pruned"}
    /\ spent \in 0..BudgetCeiling
    /\ reserved \in 0..BudgetCeiling
    /\ extMode \in BOOLEAN
    /\ extCheckedOut \in BOOLEAN
    /\ extSub \in {"none", "pending", "claimed", "consumed"}
    /\ hasResumeArchive \in BOOLEAN
    /\ instrState \in {"none", "queued", "delivered", "resolved"}
    /\ instrAttempt \in 0..MaxAttempts
    /\ intvState \in {"none", "pending", "delivered"}
    /\ remCount \in 0..MaxRemediation
    /\ remStatus \in {"none", "pending", "verifying", "succeeded", "failed", "cancelled"}
    /\ relStatus \in {"promotion_approved", "promoting", "promoted", "released", "failed", "cancelled"}
    /\ promoteStage \in {"none", "running", "passed", "failed"}
    /\ relThreadActive \in BOOLEAN
    /\ relWasCancelled \in BOOLEAN

Init ==
    /\ rootStatus = "selected"
    /\ packetStatus = "selected"
    /\ approved = FALSE
    /\ jobKind = "plan"
    /\ jobStatus = "ready"
    /\ attId = 0
    /\ attStatus = "none"
    /\ archived = FALSE
    /\ cleanupStatus = "none"
    /\ spent = 0
    /\ reserved = 0
    /\ extMode \in BOOLEAN
    /\ extCheckedOut = FALSE
    /\ extSub = "none"
    /\ hasResumeArchive = FALSE
    /\ instrState = "none"
    /\ instrAttempt = 0
    /\ intvState = "none"
    /\ remCount = 0
    /\ remStatus = "none"
    /\ relStatus = "promotion_approved"
    /\ promoteStage = "none"
    /\ relThreadActive = FALSE
    /\ relWasCancelled = FALSE

\* ---- 1. Planning & Approval (stays in "planning", never "running"!) ----

StartPlanning ==
    /\ rootStatus = "selected"
    /\ rootStatus' = "planning"
    /\ packetStatus' = "planning"
    /\ jobKind' = "plan"
    /\ jobStatus' = "ready"
    /\ UNCHANGED <<hasResumeArchive, approved, attId, attStatus, archived, cleanupStatus,
                   spent, reserved, extMode, extCheckedOut, extSub,
                   instrState, instrAttempt, intvState, remCount, remStatus,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

ClaimPlan ==
    /\ rootStatus = "planning"
    /\ jobKind = "plan"
    /\ jobStatus = "ready"
    /\ attId < MaxAttempts
    /\ spent + reserved + AttemptCost <= BudgetCeiling
    /\ rootStatus' = "planning"       \* FIX 1: planning stays "planning"!
    /\ packetStatus' = "planning"
    /\ jobStatus' = "leased"
    /\ attId' = attId + 1
    /\ attStatus' = "leased"
    /\ archived' = FALSE
    /\ cleanupStatus' = "none"
    /\ reserved' = reserved + AttemptCost
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, spent, extMode, extCheckedOut, extSub,
                   instrState, instrAttempt, intvState, remCount, remStatus,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

FinishPlanOk ==
    /\ jobKind = "plan"
    /\ jobStatus = "leased"
    /\ attStatus = "leased"
    /\ rootStatus' = "awaiting_approval"
    /\ packetStatus' = "awaiting_approval"
    /\ jobStatus' = "succeeded"
    /\ attStatus' = "succeeded"
    /\ archived' = TRUE
    /\ cleanupStatus' = "archived"
    /\ spent' = spent + AttemptCost
    /\ reserved' = reserved - AttemptCost
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, attId, extMode, extCheckedOut, extSub,
                   instrState, instrAttempt, intvState, remCount, remStatus,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

HumanApprove ==
    /\ rootStatus = "awaiting_approval"
    /\ rootStatus' = "approved"
    /\ packetStatus' = "approved"
    /\ approved' = TRUE
    /\ jobKind' = "implement"
    /\ jobStatus' = "ready"
    /\ UNCHANGED <<hasResumeArchive, attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* ---- 2. External Checkout & Submission (strictly requires approved!) ----

ExternalCheckout ==
    /\ extMode
    /\ approved
    /\ rootStatus \in {"approved", "running"}
    /\ ~extCheckedOut
    /\ extCheckedOut' = TRUE
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extSub, instrState, instrAttempt, intvState,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

ExternalSubmit ==
    /\ extMode
    /\ approved
    /\ extCheckedOut
    /\ extSub = "none"
    /\ rootStatus \in {"approved", "running"}
    /\ extSub' = "pending"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, instrState, instrAttempt, intvState,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* ---- 3. Task Instructions & Operator Interventions ----

AdmitTaskInstruction ==
    /\ approved
    /\ rootStatus \in {"approved", "running", "interrupted"}
    /\ jobKind = "implement"
    /\ instrState = "none"
    /\ instrState' = "queued"
    /\ instrAttempt' = IF attStatus \in ActiveAttempts THEN attId ELSE 0
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, intvState, remCount,
                   remStatus, relStatus, promoteStage, relThreadActive,
                   relWasCancelled>>

\* FIX 4: Interventions rejected on ALL terminal roots (including failed!).
QueueIntervention ==
    /\ rootStatus \notin TerminalRoots
    /\ approved
    /\ jobKind \in {"implement", "remediate"}
    /\ intvState = "none"
    /\ intvState' = "pending"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* ---- 4. Claim, Start, Unstarted-Release, Finish, Interrupt, Cancel ----

ClaimImplOrRem ==
    /\ approved
    /\ rootStatus \in {"approved", "running"}
    /\ jobKind \in {"implement", "remediate"}
    /\ jobStatus = "ready"
    /\ (~extMode \/ jobKind = "remediate" \/ extSub = "pending" \/ hasResumeArchive)
    /\ attId < MaxAttempts
    /\ spent + reserved + AttemptCost <= BudgetCeiling
    /\ rootStatus' = "running"
    /\ packetStatus' = "running"
    /\ jobStatus' = "leased"
    /\ attId' = attId + 1
    /\ attStatus' = "leased"
    /\ archived' = FALSE
    /\ cleanupStatus' = "none"
    /\ reserved' = reserved + AttemptCost
    /\ extSub' = IF extMode /\ jobKind = "implement" /\ extSub = "pending"
                 THEN "claimed" ELSE extSub
    /\ instrAttempt' = IF instrState = "queued" /\ instrAttempt = 0
                       THEN attId + 1 ELSE instrAttempt
    /\ intvState' = IF intvState = "pending" THEN "delivered" ELSE intvState
    /\ UNCHANGED <<approved, jobKind, spent, extMode, extCheckedOut,
                   hasResumeArchive, instrState, remCount, remStatus,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

StartAttempt ==
    /\ attStatus = "leased"
    /\ jobStatus = "leased"
    /\ attStatus' = "running"
    /\ extSub' = IF extSub = "claimed" THEN "consumed" ELSE extSub
    /\ instrState' = IF instrState = "queued" /\ instrAttempt = attId
                     THEN "delivered" ELSE instrState
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, archived, cleanupStatus, spent, reserved, extMode,
                   extCheckedOut, instrAttempt, intvState, remCount, remStatus,
                   relStatus, promoteStage, relThreadActive, relWasCancelled>>

\* FIX 2: Atomic rollback of submission, instruction binding, intervention & reservation!
ReleaseUnstartedClaim ==
    /\ attStatus = "leased"
    /\ jobStatus = "leased"
    /\ jobStatus' = "ready"
    /\ attStatus' = "not_started"
    /\ reserved' = reserved - AttemptCost
    /\ extSub' = IF extSub = "claimed" THEN "pending" ELSE extSub
    /\ instrAttempt' = IF instrAttempt = attId THEN 0 ELSE instrAttempt
    /\ intvState' = IF intvState = "delivered" THEN "pending" ELSE intvState
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, attId,
                   archived, cleanupStatus, spent, extMode, extCheckedOut,
                   instrState, remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

FinishImplOrRemOk ==
    /\ jobKind \in {"implement", "remediate"}
    /\ jobStatus = "leased"
    /\ attStatus = "running"
    /\ rootStatus' = "awaiting_review"
    /\ packetStatus' = "awaiting_review"
    /\ jobStatus' = "succeeded"
    /\ attStatus' = "succeeded"
    /\ archived' = TRUE
    /\ cleanupStatus' = "archived"
    /\ spent' = spent + AttemptCost
    /\ reserved' = reserved - AttemptCost
    /\ instrState' = IF instrState \in {"queued", "delivered"} /\ instrAttempt = attId
                     THEN "resolved" ELSE instrState
    /\ instrAttempt' = 0
    /\ remStatus' = IF jobKind = "remediate" THEN "succeeded" ELSE remStatus
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, attId, extMode, extCheckedOut, extSub,
                   intvState, remCount, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* FIX 3: Interruption atomically unbinds task_instruction back to queued (instrAttempt=0)!
AttemptInterrupted ==
    /\ jobKind \in {"implement", "remediate"}
    /\ jobStatus = "leased"
    /\ attStatus = "running"
    /\ rootStatus' = "interrupted"
    /\ packetStatus' = "interrupted"
    /\ jobStatus' = "interrupted"
    /\ attStatus' = "failed"
    /\ archived' = TRUE
    /\ hasResumeArchive' = TRUE
    /\ cleanupStatus' = "archived"
    /\ spent' = spent + AttemptCost
    /\ reserved' = reserved - AttemptCost
    /\ instrState' = IF instrState = "delivered" /\ instrAttempt = attId
                     THEN "queued" ELSE instrState
    /\ instrAttempt' = IF instrAttempt = attId THEN 0 ELSE instrAttempt
    /\ UNCHANGED <<approved, jobKind, attId, extMode, extCheckedOut, extSub,
                   intvState, remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

ResumeInterrupted ==
    /\ rootStatus = "interrupted"
    /\ jobStatus = "interrupted"
    /\ rootStatus' = "running"
    /\ packetStatus' = "running"
    /\ jobStatus' = "ready"
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, attId, attStatus, archived,
                   cleanupStatus, spent, reserved, extMode, extCheckedOut,
                   extSub, instrState, instrAttempt, intvState, remCount,
                   remStatus, relStatus, promoteStage, relThreadActive,
                   relWasCancelled>>

\* FIX 5: Cancel updates root, packet, job, remediation pass, and instruction cleanly!
RequestCancelRunning ==
    /\ attStatus \in {"leased", "running"}
    /\ jobStatus = "leased"
    /\ jobStatus' = "cancelling"
    /\ attStatus' = "cancelling"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, attId,
                   archived, cleanupStatus, spent, reserved, extMode,
                   extCheckedOut, extSub, instrState, instrAttempt, intvState,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

FinishCancelled ==
    /\ attStatus = "cancelling"
    /\ jobStatus = "cancelling"
    /\ jobStatus' = "cancelled"
    /\ attStatus' = "cancelled"
    /\ archived' = TRUE
    /\ cleanupStatus' = "archived"
    /\ reserved' = reserved - AttemptCost
    /\ instrState' = IF instrState = "delivered" /\ instrAttempt = attId
                     THEN "queued" ELSE instrState
    /\ instrAttempt' = IF instrAttempt = attId THEN 0 ELSE instrAttempt
    /\ IF jobKind = "remediate" THEN
         /\ rootStatus' = "awaiting_review"
         /\ packetStatus' = "awaiting_review"
         /\ remStatus' = "cancelled"
       ELSE
         /\ rootStatus' = "cancelled"
         /\ packetStatus' = "cancelled"
         /\ remStatus' = remStatus
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, attId, spent, extMode, extCheckedOut,
                   extSub, intvState, remCount, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* ---- 5. Remediation & Acceptance ----

TriggerRemediation ==
    /\ rootStatus = "awaiting_review"
    /\ remCount < MaxRemediation
    /\ attId < MaxAttempts
    /\ spent + reserved + AttemptCost <= BudgetCeiling
    /\ rootStatus' = "running"
    /\ packetStatus' = "running"
    /\ jobKind' = "remediate"
    /\ jobStatus' = "ready"
    /\ remCount' = remCount + 1
    /\ remStatus' = "pending"
    /\ UNCHANGED <<hasResumeArchive, approved, attId, attStatus, archived, cleanupStatus,
                   spent, reserved, extMode, extCheckedOut, extSub,
                   instrState, instrAttempt, intvState, relStatus,
                   promoteStage, relThreadActive, relWasCancelled>>

AcceptRoot ==
    /\ rootStatus = "awaiting_review"
    /\ approved
    /\ instrState \in {"none", "resolved"}
    /\ rootStatus' = "accepted"
    /\ packetStatus' = "accepted"
    /\ UNCHANGED <<hasResumeArchive, approved, jobKind, jobStatus, attId, attStatus, archived,
                   cleanupStatus, spent, reserved, extMode, extCheckedOut,
                   extSub, instrState, instrAttempt, intvState, remCount,
                   remStatus, relStatus, promoteStage, relThreadActive,
                   relWasCancelled>>

\* ---- 6. Cleanup & GC (strict archive-before-delete) ----

CleanupWorkspace ==
    /\ attStatus \notin ActiveAttempts
    /\ archived = TRUE
    /\ cleanupStatus = "archived"
    /\ cleanupStatus' = "cleaned"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, spent, reserved, extMode,
                   extCheckedOut, extSub, instrState, instrAttempt, intvState,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

PruneArchive ==
    /\ rootStatus \in TerminalRoots
    /\ attStatus \notin ActiveAttempts
    /\ archived = TRUE
    /\ cleanupStatus = "cleaned"
    /\ cleanupStatus' = "archive_pruned"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, spent, reserved, extMode,
                   extCheckedOut, extSub, instrState, instrAttempt, intvState,
                   remCount, remStatus, relStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

\* ---- 7. Release Machine (locked cancel + crash-safe promote recovery) ----

StartPromote ==
    /\ relStatus = "promotion_approved"
    /\ ~relThreadActive
    /\ relStatus' = "promoting"
    /\ promoteStage' = "running"
    /\ relThreadActive' = TRUE
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, relWasCancelled>>

\* FIX 6: Cancel is refused once promoting has already committed promoteStage="passed",
\* and otherwise atomically cancels + stops relThreadActive under the release lock.
CancelRelease ==
    /\ relStatus \notin {"released", "cancelled", "promoted"}
    /\ ~(relStatus = "promoting" /\ promoteStage = "passed")
    /\ relStatus' = "cancelled"
    /\ relThreadActive' = FALSE
    /\ relWasCancelled' = TRUE
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, promoteStage>>

PromoteStagePasses ==
    /\ relThreadActive
    /\ relStatus = "promoting"
    /\ promoteStage = "running"
    /\ promoteStage' = "passed"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, relStatus, relThreadActive,
                   relWasCancelled>>

FinishPromote ==
    /\ relThreadActive
    /\ relStatus = "promoting"    \* guarded under lock: never overwrites cancelled!
    /\ promoteStage = "passed"
    /\ relStatus' = "promoted"
    /\ relThreadActive' = FALSE
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, promoteStage,
                   relWasCancelled>>

CrashDuringPromote ==
    /\ relThreadActive
    /\ relStatus = "promoting"
    /\ relThreadActive' = FALSE
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, relStatus, promoteStage,
                   relWasCancelled>>

\* FIX 7: Startup recovery handles BOTH crashed running AND crashed after promoteStage="passed"!
RecoverPromotingRelease ==
    /\ relStatus = "promoting"
    /\ ~relThreadActive
    /\ IF promoteStage = "passed" THEN
         /\ relStatus' = "promoted"
         /\ promoteStage' = "passed"
       ELSE
         /\ relStatus' = "failed"
         /\ promoteStage' = "failed"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, relThreadActive,
                   relWasCancelled>>

CloseRelease ==
    /\ relStatus = "promoted"
    /\ ~relThreadActive
    /\ relStatus' = "released"
    /\ UNCHANGED <<hasResumeArchive, rootStatus, packetStatus, approved, jobKind, jobStatus,
                   attId, attStatus, archived, cleanupStatus, spent, reserved,
                   extMode, extCheckedOut, extSub, instrState, instrAttempt,
                   intvState, remCount, remStatus, promoteStage,
                   relThreadActive, relWasCancelled>>

Next ==
    \/ StartPlanning
    \/ ClaimPlan
    \/ FinishPlanOk
    \/ HumanApprove
    \/ ExternalCheckout
    \/ ExternalSubmit
    \/ AdmitTaskInstruction
    \/ QueueIntervention
    \/ ClaimImplOrRem
    \/ StartAttempt
    \/ ReleaseUnstartedClaim
    \/ FinishImplOrRemOk
    \/ AttemptInterrupted
    \/ ResumeInterrupted
    \/ RequestCancelRunning
    \/ FinishCancelled
    \/ TriggerRemediation
    \/ AcceptRoot
    \/ CleanupWorkspace
    \/ PruneArchive
    \/ StartPromote
    \/ CancelRelease
    \/ PromoteStagePasses
    \/ FinishPromote
    \/ CrashDuringPromote
    \/ RecoverPromotingRelease
    \/ CloseRelease

Fairness ==
    /\ WF_vars(RecoverPromotingRelease)
    /\ WF_vars(CloseRelease)
    /\ WF_vars(FinishPromote)

Spec == Init /\ [][Next]_vars /\ Fairness

\* ---- Safety Invariants ----

InvNoPreApprovalExecutionOrCheckout ==
    /\ (extCheckedOut => approved)
    /\ (rootStatus \in {"running", "awaiting_review", "accepted"} => approved)

InvSubmissionNotLost ==
    (extMode /\ jobKind = "implement" /\ jobStatus = "ready" /\ attStatus = "not_started")
        => (extSub = "pending" \/ hasResumeArchive)

InvNoOrphanedInstruction ==
    (attStatus \notin ActiveAttempts) => (instrAttempt = 0)

InvInterventionNotLostOnUnstarted ==
    (jobStatus = "ready" /\ attStatus = "not_started") => (intvState /= "delivered")

InvTerminalRootNoActiveAttempt ==
    (rootStatus \in TerminalRoots) => (attStatus \notin ActiveAttempts)

InvArchiveBeforeCleanup ==
    (cleanupStatus \in {"cleaned", "archive_pruned"}) => archived

InvBudgetSound ==
    /\ spent + reserved <= BudgetCeiling
    /\ (attStatus \notin ActiveAttempts => reserved = 0)

InvPacketMatchesRoot ==
    packetStatus = rootStatus

InvCancelledReleaseStaysCancelled ==
    relWasCancelled => (relStatus = "cancelled")

\* ---- Liveness Property ----

\* Any crashed or active promoting release eventually reaches a settled state (promoted/released/failed/cancelled).
ReleaseNoStrandedPromoting ==
    [](relStatus = "promoting" /\ ~relThreadActive => <>(relStatus \in {"promoted", "released", "failed", "cancelled"}))

=============================================================================
