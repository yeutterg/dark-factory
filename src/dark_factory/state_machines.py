"""Explicit, declarative state-machine definitions and atomic SQL transition guards.

Mirrors the TLC-verified specification in ``specs/tla/DarkFactory.tla``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from dark_factory.control.base import ControllerError
from dark_factory.models import AttemptStatus, JobStatus, WorkStatus


class InvalidTransitionError(ControllerError):
    """Raised when an entity attempts a transition disallowed by its state machine."""


class CleanupStatus(StrEnum):
    ARCHIVED = "archived"
    CLEANED = "cleaned"
    CLEANUP_FAILED = "cleanup_failed"
    ARCHIVE_FAILED = "archive_failed"
    ARCHIVE_PRUNED = "archive_pruned"


class InterruptionOutcome(StrEnum):
    PENDING = "pending"
    AUTO_RESUMED = "auto_resumed"
    ASKED = "asked"
    RESUMED = "resumed"
    STOPPED = "stopped"
    SUPERSEDED = "superseded"


class RemediationStatus(StrEnum):
    PENDING = "pending"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class InterventionStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"


class TaskInstructionState(StrEnum):
    QUEUED = "queued"
    DELIVERED = "delivered"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class ReleaseStatus(StrEnum):
    ASSEMBLED = "assembled"
    BUILDING = "building"
    AWAITING_PACKAGE_APPROVAL = "awaiting_package_approval"
    PACKAGE_APPROVED = "package_approved"
    STAGING = "staging"
    VERIFYING = "verifying"
    AWAITING_PROMOTION_APPROVAL = "awaiting_promotion_approval"
    PROMOTION_APPROVED = "promotion_approved"
    PROMOTING = "promoting"
    PROMOTED = "promoted"
    RELEASED = "released"
    FAILED = "failed"
    CANCELLED = "cancelled"


class QualityRunStatus(StrEnum):
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"


class CompletenessStatus(StrEnum):
    PENDING = "pending"
    BUDGET_UNAVAILABLE = "budget_unavailable"
    RECORDED = "recorded"
    UNAVAILABLE = "unavailable"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class StateMachine:
    """Declarative transition table enforced atomically against SQLite."""

    name: str
    table: str
    column: str
    transitions: dict[str, frozenset[str]]
    terminal: frozenset[str] = frozenset()

    def allowed_sources(self, to_state: str) -> frozenset[str]:
        return frozenset(
            src for src, targets in self.transitions.items() if to_state in targets
        )

    def can_transition(self, from_state: str, to_state: str) -> bool:
        return to_state in self.transitions.get(from_state, frozenset())

    def transition(
        self,
        store: Any,
        row_id: str,
        to_state: str,
        *,
        from_states: set[str] | frozenset[str] | None = None,
        extra_sql: str = "",
        extra_params: tuple[Any, ...] = (),
        id_column: str = "id",
    ) -> None:
        """Atomically transition one row with ``WHERE <col> IN (...)`` guard."""
        allowed = self.allowed_sources(to_state)
        if from_states is not None:
            allowed = allowed & frozenset(from_states)
        if not allowed:
            raise InvalidTransitionError(
                f"{self.name}: no allowed source state for transition to {to_state!r}"
            )
        ordered = sorted(allowed)
        placeholders = ",".join("?" for _ in ordered)
        set_clause = f"{self.column}=?" + (f", {extra_sql}" if extra_sql else "")
        cursor = store.execute(
            f"UPDATE {self.table} SET {set_clause} "
            f"WHERE {id_column}=? AND {self.column} IN ({placeholders})",
            (to_state, *extra_params, row_id, *ordered),
        )
        if cursor.rowcount != 1:
            current = store.one(
                f"SELECT {self.column} FROM {self.table} WHERE {id_column}=?",
                (row_id,),
            )
            cur_val = current[0] if current else None
            raise InvalidTransitionError(
                f"{self.name}({row_id}): illegal transition {cur_val!r} -> {to_state!r}"
            )


WORK_ITEM_SM = StateMachine(
    name="work_item",
    table="work_items",
    column="status",
    transitions={
        WorkStatus.SELECTED: frozenset(
            {WorkStatus.PLANNING, WorkStatus.FAILED, WorkStatus.CANCELLED}
        ),
        WorkStatus.PLANNING: frozenset(
            {
                WorkStatus.PLANNING,
                WorkStatus.AWAITING_APPROVAL,
                WorkStatus.INTERRUPTED,
                WorkStatus.FAILED,
                WorkStatus.CANCELLED,
            }
        ),
        WorkStatus.AWAITING_APPROVAL: frozenset(
            {
                WorkStatus.PLANNING,
                WorkStatus.APPROVED,
                WorkStatus.REJECTED,
                WorkStatus.CANCELLED,
                WorkStatus.FAILED,
            }
        ),
        WorkStatus.APPROVED: frozenset(
            {WorkStatus.RUNNING, WorkStatus.FAILED, WorkStatus.CANCELLED}
        ),
        WorkStatus.RUNNING: frozenset(
            {
                WorkStatus.RUNNING,
                WorkStatus.AWAITING_APPROVAL,
                WorkStatus.AWAITING_REVIEW,
                WorkStatus.INTERRUPTED,
                WorkStatus.FAILED,
                WorkStatus.CANCELLED,
            }
        ),
        WorkStatus.AWAITING_REVIEW: frozenset(
            {
                WorkStatus.RUNNING,
                WorkStatus.ACCEPTED,
                WorkStatus.REJECTED,
                WorkStatus.CANCELLED,
                WorkStatus.FAILED,
            }
        ),
        WorkStatus.INTERRUPTED: frozenset(
            {
                WorkStatus.PLANNING,
                WorkStatus.RUNNING,
                WorkStatus.AWAITING_REVIEW,
                WorkStatus.FAILED,
                WorkStatus.CANCELLED,
            }
        ),
        WorkStatus.FAILED: frozenset({WorkStatus.PLANNING}),
        WorkStatus.REJECTED: frozenset({WorkStatus.PLANNING}),
        WorkStatus.CANCELLED: frozenset({WorkStatus.PLANNING}),
        WorkStatus.ACCEPTED: frozenset(),
    },
    terminal=frozenset(
        {
            WorkStatus.ACCEPTED,
            WorkStatus.FAILED,
            WorkStatus.REJECTED,
            WorkStatus.CANCELLED,
        }
    ),
)

ATTEMPT_SM = StateMachine(
    name="attempt",
    table="attempts",
    column="status",
    transitions={
        AttemptStatus.LEASED: frozenset(
            {
                AttemptStatus.LEASED,
                AttemptStatus.RUNNING,
                AttemptStatus.CANCELLING,
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
                AttemptStatus.CANCELLED,
                AttemptStatus.TIMED_OUT,
                AttemptStatus.NOT_STARTED,
            }
        ),
        AttemptStatus.RUNNING: frozenset(
            {
                AttemptStatus.RUNNING,
                AttemptStatus.CANCELLING,
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
                AttemptStatus.CANCELLED,
                AttemptStatus.TIMED_OUT,
            }
        ),
        AttemptStatus.CANCELLING: frozenset(
            {
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
                AttemptStatus.CANCELLED,
                AttemptStatus.TIMED_OUT,
            }
        ),
        AttemptStatus.SUCCEEDED: frozenset(),
        AttemptStatus.FAILED: frozenset(),
        AttemptStatus.CANCELLED: frozenset(),
        AttemptStatus.TIMED_OUT: frozenset(),
        AttemptStatus.NOT_STARTED: frozenset(),
    },
    terminal=frozenset(
        {
            AttemptStatus.SUCCEEDED,
            AttemptStatus.FAILED,
            AttemptStatus.CANCELLED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.NOT_STARTED,
        }
    ),
)

RELEASE_SM = StateMachine(
    name="release",
    table="releases",
    column="status",
    transitions={
        ReleaseStatus.ASSEMBLED: frozenset(
            {
                ReleaseStatus.BUILDING,
                ReleaseStatus.AWAITING_PACKAGE_APPROVAL,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.BUILDING: frozenset(
            {
                ReleaseStatus.BUILDING,
                ReleaseStatus.AWAITING_PACKAGE_APPROVAL,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.AWAITING_PACKAGE_APPROVAL: frozenset(
            {
                ReleaseStatus.PACKAGE_APPROVED,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.PACKAGE_APPROVED: frozenset(
            {
                ReleaseStatus.STAGING,
                ReleaseStatus.VERIFYING,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.STAGING: frozenset(
            {
                ReleaseStatus.STAGING,
                ReleaseStatus.VERIFYING,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.VERIFYING: frozenset(
            {
                ReleaseStatus.VERIFYING,
                ReleaseStatus.AWAITING_PROMOTION_APPROVAL,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.AWAITING_PROMOTION_APPROVAL: frozenset(
            {
                ReleaseStatus.PROMOTION_APPROVED,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.PROMOTION_APPROVED: frozenset(
            {
                ReleaseStatus.PROMOTING,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.PROMOTING: frozenset(
            {
                ReleaseStatus.PROMOTED,
                ReleaseStatus.FAILED,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.PROMOTED: frozenset(
            {ReleaseStatus.RELEASED, ReleaseStatus.FAILED}
        ),
        ReleaseStatus.FAILED: frozenset(
            {
                ReleaseStatus.ASSEMBLED,
                ReleaseStatus.PACKAGE_APPROVED,
                ReleaseStatus.AWAITING_PROMOTION_APPROVAL,
                ReleaseStatus.CANCELLED,
            }
        ),
        ReleaseStatus.RELEASED: frozenset(),
        ReleaseStatus.CANCELLED: frozenset(),
    },
    terminal=frozenset({ReleaseStatus.RELEASED, ReleaseStatus.CANCELLED}),
)

QUALITY_RUN_SM = StateMachine(
    name="quality_run",
    table="quality_runs",
    column="status",
    transitions={
        QualityRunStatus.RUNNING: frozenset(
            {QualityRunStatus.COMPLETE, QualityRunStatus.FAILED}
        ),
        QualityRunStatus.COMPLETE: frozenset(),
        QualityRunStatus.FAILED: frozenset(),
    },
    terminal=frozenset({QualityRunStatus.COMPLETE, QualityRunStatus.FAILED}),
)

COMPLETENESS_SM = StateMachine(
    name="completeness_assessment",
    table="completeness_assessments",
    column="status",
    transitions={
        CompletenessStatus.PENDING: frozenset(
            {
                CompletenessStatus.RECORDED,
                CompletenessStatus.UNAVAILABLE,
                CompletenessStatus.INTERRUPTED,
            }
        ),
        CompletenessStatus.BUDGET_UNAVAILABLE: frozenset(),
        CompletenessStatus.RECORDED: frozenset(),
        CompletenessStatus.UNAVAILABLE: frozenset(),
        CompletenessStatus.INTERRUPTED: frozenset(),
    },
    terminal=frozenset(
        {
            CompletenessStatus.BUDGET_UNAVAILABLE,
            CompletenessStatus.RECORDED,
            CompletenessStatus.UNAVAILABLE,
            CompletenessStatus.INTERRUPTED,
        }
    ),
)

__all__ = [
    "ATTEMPT_SM",
    "COMPLETENESS_SM",
    "QUALITY_RUN_SM",
    "RELEASE_SM",
    "WORK_ITEM_SM",
    "AttemptStatus",
    "CleanupStatus",
    "CompletenessStatus",
    "InterruptionOutcome",
    "InterventionStatus",
    "InvalidTransitionError",
    "JobStatus",
    "QualityRunStatus",
    "ReleaseStatus",
    "RemediationStatus",
    "StateMachine",
    "TaskInstructionState",
    "WorkStatus",
]
