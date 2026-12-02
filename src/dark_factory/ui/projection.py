"""Credential-free, JSON-safe controller view for local and remote TUIs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from dark_factory.controller import Controller
from dark_factory.resume_policy import CATEGORY_TEXT

TERMINAL = frozenset({"accepted", "cancelled", "failed", "rejected"})
NEEDS_HUMAN = frozenset(
    {"selected", "awaiting_approval", "awaiting_review", "rejected", "interrupted"}
)
PIPELINE_STAGES = (
    "intake",
    "plan",
    "critique",
    "approve",
    "implement",
    "build",
    "test",
    "review",
    "accept",
)
RELEASE_STAGES = (
    "assemble",
    "build",
    "test",
    "package",
    "stage",
    "verify",
    "promote",
    "rollback",
    "close",
)


def _json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _age(value: str | None) -> str:
    if not value:
        return "—"
    try:
        then = datetime.fromisoformat(value)
        if then.tzinfo is None:
            then = then.replace(tzinfo=UTC)
        seconds = max(0, int((datetime.now(UTC) - then).total_seconds()))
    except ValueError:
        return "—"
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _recent(value: str | None, seconds: int) -> bool:
    if not value:
        return False
    try:
        then = datetime.fromisoformat(value)
        if then.tzinfo is None:
            then = then.replace(tzinfo=UTC)
        return (datetime.now(UTC) - then).total_seconds() <= seconds
    except ValueError:
        return False


def _external_number(external_id: str) -> str:
    marker = ":issue:"
    return external_id.rsplit(marker, 1)[-1] if marker in external_id else external_id


def _accepted_today(value: str | None, timezone: ZoneInfo) -> bool:
    if not value:
        return False
    try:
        accepted = datetime.fromisoformat(value)
        if accepted.tzinfo is None:
            accepted = accepted.replace(tzinfo=UTC)
        return accepted.astimezone(timezone).date() == datetime.now(timezone).date()
    except ValueError:
        return False


def _safe_route(route: Any) -> dict[str, Any]:
    return {
        "id": route.id,
        "role": route.role,
        "model": route.model,
        "provider": route.provider,
        "harness": route.harness,
        "harness_version": route.harness_version,
        "billing_account": route.billing_account,
        "region": route.region,
        "environment": route.environment,
        "account_kind": route.account_kind,
        "auth_reference": route.auth_env,
    }


def _candidate_diff(
    controller: Controller, row: Any, candidates: dict[str, Any]
) -> str:
    candidate = candidates.get(row["repo"], {})
    archive = candidate.get("archive") if isinstance(candidate, dict) else None
    if not isinstance(archive, str) or not archive:
        return ""
    path = controller.store.resolve_path(archive) / "diff.patch"
    try:
        if not path.is_file() or path.is_symlink():
            return ""
        limit = min(controller.cfg.max_output_bytes, 200_000)
        with path.open("rb") as source:
            data = source.read(limit + 1)
    except OSError:
        return ""
    suffix = "\n\n[diff truncated by operator projection]" if len(data) > limit else ""
    return data[:limit].decode("utf-8", errors="replace") + suffix


def _subprocess_handles(controller: Controller) -> dict[str, dict[str, Any]]:
    """Load recent attempt subprocess handles once per projection pass."""
    handles: dict[str, dict[str, Any]] = {}
    for row in controller.store.query(
        "SELECT payload_json FROM audit WHERE action='attempt.subprocess' "
        "ORDER BY rowid DESC LIMIT 200"
    ):
        payload = _json(row["payload_json"], {})
        aid = payload.get("attempt_id") if isinstance(payload, dict) else None
        if isinstance(aid, str) and aid and aid not in handles:
            handles[aid] = payload
    return handles


def _steps(
    controller: Controller,
    jobs: list[dict[str, Any]],
    handles: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """One row per planned job with its latest attempt and recorded spend."""

    handle_map = handles if handles is not None else _subprocess_handles(controller)
    steps = []
    for job in jobs:
        spec = _json(job["spec_json"], {})
        attempts = controller.store.query(
            """SELECT id,status,worker_id,route_id,started_at,ended_at,deadline,
            cost_cents,error FROM attempts WHERE job_id=? ORDER BY started_at,rowid""",
            (job["id"],),
        )
        latest = dict(attempts[-1]) if attempts else {}
        subprocess = handle_map.get(latest["id"]) if latest.get("id") else None
        steps.append(
            {
                "id": job["id"],
                "name": spec.get("job_id") or job["kind"],
                "kind": job["kind"],
                "status": job["status"],
                "repair": bool(spec.get("repair")),
                "role": spec.get("role"),
                "checks": spec.get("check_names", []),
                "budget_cents": spec.get("budget_cents", 0),
                "timeout_seconds": spec.get("timeout_seconds", 0),
                "attempt_count": len(attempts),
                "spent_cents": sum(a["cost_cents"] or 0 for a in attempts),
                "attempt_id": latest.get("id"),
                "attempt_status": latest.get("status"),
                "worker_id": latest.get("worker_id") or job["worker_id"],
                "route_id": latest.get("route_id"),
                "started_at": latest.get("started_at"),
                "ended_at": latest.get("ended_at"),
                "deadline": latest.get("deadline"),
                "error": latest.get("error"),
                "subprocess": subprocess,
            }
        )
    return steps


def _interruption(controller: Controller, root_id: str) -> dict[str, Any] | None:
    """The latest interruption of this work and what was decided about it."""

    row = controller.store.one(
        "SELECT * FROM interruptions WHERE root_id=? ORDER BY at DESC,id DESC LIMIT 1",
        (root_id,),
    )
    if not row:
        return None
    verdict = _json(row["verdict_json"], {})
    return {
        "job_id": row["job_id"],
        "attempt_id": row["attempt_id"],
        "at": row["at"],
        "category": row["category"],
        "cause": CATEGORY_TEXT.get(row["category"], row["category"]),
        "detail": row["detail"],
        "outcome": row["outcome"],
        "recommendation": verdict.get("recommendation", "resume"),
        "reasons": verdict.get("reasons", []),
        "blockers": verdict.get("blockers", []),
        "actor": row["actor"],
    }


def _questions(row: Any) -> list[dict[str, Any]]:
    """Blocking or pending planner questions recorded on this item."""
    raw = (
        _json(row["plan_json"], {}).get("needs_input")
        or _json(row["packet_json"], {}).get("needs_input")
        or []
    )
    return [q for q in raw if isinstance(q, dict) and q.get("question")]


def _summary(
    row: Any,
    steps: list[dict[str, Any]],
    next_action: dict,
    interruption: dict[str, Any] | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Up to three plain-language lines for an item that needs a person."""

    status = row["status"]
    proposal = _json(row["plan_json"], {}).get("proposal", {})
    lines: list[str] = []
    if status == "awaiting_approval":
        if proposal.get("what"):
            lines.append(str(proposal["what"]))
        planned = [s for s in steps if not s["repair"]]
        reserve = len(steps) - len(planned)
        line = f"{len(planned)} steps within {_cents(row['spending_ceiling_cents'])}."
        if reserve:
            line += " One fix is held in reserve inside the same budget."
        lines.append(line)
        assumptions = proposal.get("assumptions") or []
        if assumptions:
            lines.append("Assumes " + str(assumptions[0]).rstrip(".") + ".")
    elif status == "awaiting_review":
        if proposal.get("what"):
            lines.append(str(proposal["what"]))
        if next_action.get("kind") == "human_review":
            lines.append("All automated checks and the independent review passed.")
        elif next_action.get("reason"):
            lines.append(str(next_action["reason"]).capitalize() + ".")
    elif status == "selected":
        lines.append("Not planned yet. Planning reads the issue and proposes steps.")
    elif status == "interrupted" and questions:
        first = questions[0]
        lines.append("Question: " + str(first.get("question", "")).strip())
        if first.get("recommendation"):
            lines.append("Suggested: " + str(first.get("recommendation", "")).strip())
        lines.append("Press y to answer and continue planning.")
    elif status == "interrupted" and interruption:
        step = next((s for s in steps if s["id"] == interruption["job_id"]), None)
        name = step["name"] if step else "A step"
        lines.append(f"{name} was interrupted: {interruption['cause']}.")
        if interruption["blockers"]:
            lines.append("Can't resume: " + "; ".join(interruption["blockers"]) + ".")
        else:
            lines.append(
                "Resuming continues from its saved work."
                if interruption["recommendation"] == "resume"
                else "Stopping is recommended; resuming may repeat the problem."
            )
        if interruption["reasons"]:
            lines.append("Why it waits: " + interruption["reasons"][-1] + ".")
    elif next_action.get("kind") == "blocked":
        failed = next(
            (s for s in steps if s["status"] in {"failed", "timed_out"}), None
        )
        if failed and failed.get("error"):
            lines.append(f"{failed['name']} stopped: {failed['error']}")
        elif next_action.get("reason"):
            lines.append(str(next_action["reason"]).capitalize() + ".")
        if next_action.get("next_step"):
            lines.append(str(next_action["next_step"]))
    return lines[:3]


def _cents(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _work_item(
    controller: Controller,
    row: Any,
    include_detail: bool = False,
    subprocess_handles: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    jobs = controller.jobs(row["id"])
    steps = _steps(controller, jobs, subprocess_handles)
    continuation = controller.continuation(row["id"])
    work = continuation["work"]
    active = next((item for item in work if item["state"] == "running"), None)
    queued = next((item for item in work if item["state"] == "queued"), None)
    current = active or queued
    complete = sum(item["state"] == "verified" for item in work)
    total = len(work)
    packet = _json(row["packet_json"], {}) if include_detail else {}
    plan = _json(row["plan_json"], {}) if include_detail else {}
    critique = _json(row["critique_json"], {}) if include_detail else {}
    candidates = _json(row["candidate_commits"], {}) if include_detail else {}
    diff_patch = _candidate_diff(controller, row, candidates) if include_detail else ""
    attempts = (
        [
            dict(attempt)
            for attempt in controller.store.query(
                """SELECT a.* FROM attempts a JOIN jobs j ON j.id=a.job_id
                WHERE j.work_item_id=? ORDER BY a.started_at,a.rowid""",
                (row["id"],),
            )
        ]
        if include_detail
        else []
    )
    evidence = (
        [
            dict(item)
            for item in controller.store.query(
                """SELECT e.id,e.attempt_id,e.kind,e.path,e.digest,e.payload_json,e.inputs_json
                FROM evidence e JOIN attempts a ON a.id=e.attempt_id
                JOIN jobs j ON j.id=a.job_id WHERE j.work_item_id=? ORDER BY e.id""",
                (row["id"],),
            )
        ]
        if include_detail
        else []
    )
    audits = (
        [
            dict(item)
            for item in controller.store.query(
                """SELECT at,actor,action,payload_json FROM audit
                WHERE json_extract(payload_json,'$.root')=?
                   OR json_extract(payload_json,'$.work_item_id')=?
                ORDER BY at,rowid""",
                (row["id"], row["id"]),
            )
        ]
        if include_detail
        else []
    )
    status = row["status"]
    next_action = continuation["next_action"]
    interruption = _interruption(controller, row["id"])
    questions = _questions(row)
    task_view = controller.tasks_view(row["id"])
    supervisor_usage = controller.store.one(
        """SELECT COUNT(*) calls,COALESCE(SUM(cost_cents),0) cost_cents
        FROM supervisor_calls WHERE root_id=?""",
        (row["id"],),
    )
    by_kind = {step["kind"]: step for step in steps}
    pipeline_stages = []
    for name in PIPELINE_STAGES:
        step = by_kind.get(name)
        if name == "intake":
            stage_status = "passed"
        elif name == "approve":
            stage_status = "passed" if row["approved_at"] else "awaiting_human"
        elif name == "accept":
            stage_status = "passed" if status == "accepted" else "pending"
        elif step:
            stage_status = step["status"]
        else:
            stage_status = "not_applicable"
        pipeline_stages.append(
            {
                "name": name,
                "status": stage_status,
                "runner": step.get("route_id") if step else None,
                "worker_id": step.get("worker_id") if step else None,
                "started_at": step.get("started_at") if step else None,
                "ended_at": step.get("ended_at") if step else None,
                "seconds": None,
                "cost_cents": step.get("spent_cents", 0) if step else 0,
                "summary": step.get("error") if step else "",
                "blocking_reason": (
                    next_action.get("reason", "")
                    if stage_status in {"blocked", "awaiting_human", "failed"}
                    else ""
                ),
            }
        )
    external = controller.store.one(
        "SELECT url,payload_json FROM external_reviews WHERE root_id=? ORDER BY at DESC LIMIT 1",
        (row["id"],),
    )
    return {
        "id": row["id"],
        "number": _external_number(row["external_id"]),
        "external_id": row["external_id"],
        "url": row["url"],
        "title": row["title"],
        "body": row["body"],
        "repo": row["repo"],
        "status": status,
        "origin": row["origin"],
        "stage": row["presentation_stage"],
        "spent_cents": row["spent_cents"],
        "reserved_cents": row["reserved_cents"],
        "cap_cents": row["spending_ceiling_cents"],
        "created_at": row["created_at"],
        "accepted_at": row["accepted_at"],
        "age": _age(row["created_at"]),
        "jobs_complete": complete,
        "jobs_total": total,
        "current_job": current["kind"] if current else "",
        "progress_visible": status not in {"accepted", "cancelled"},
        "plan_version": row["plan_version"],
        "approved_at": row["approved_at"],
        "steps": steps,
        "pipeline_stages": pipeline_stages,
        "pull_request": (
            {
                "url": external["url"],
                "number": _json(external["payload_json"], {}).get("number"),
                "gate_status": _json(external["payload_json"], {}).get("gate"),
            }
            if external
            else None
        ),
        "evals": {},
        "questions": questions,
        "summary": _summary(row, steps, next_action, interruption, questions),
        "interruption": interruption,
        "acceptance": controller.coverage(row["id"])
        if include_detail and row["snapshot_json"] and row["plan_json"]
        else [],
        "lane": "done"
        if status == "accepted"
        else "needs_you"
        if status in NEEDS_HUMAN
        or next_action["kind"]
        in {"human_approval", "human_review", "human_resume", "blocked"}
        else "running",
        "next_action": next_action,
        "work": work,
        "jobs": jobs if include_detail else [],
        "attempts": attempts,
        "evidence": evidence,
        "audit": audits,
        "packet": packet,
        "plan": plan,
        "critique": critique,
        "candidates": candidates,
        "diff_patch": diff_patch,
        "task_revision": task_view["revision"],
        "tasks": task_view["tasks"] if include_detail else [],
        "task_counts": {
            "complete": task_view["complete"],
            "total": task_view["total"],
            "inbox": task_view["inbox_count"],
        },
        "current_actions": task_view["current_actions"],
        "next_actions": task_view["next_actions"],
        "needs_human": task_view["needs_human"],
        "last_progress_at": task_view["last_progress_at"],
        "supervisor_usage": dict(supervisor_usage)
        if supervisor_usage
        else {"calls": 0, "cost_cents": 0},
    }


def controller_projection(
    controller: Controller,
    detail_id: str | None = None,
    release_id: str | None = None,
) -> dict[str, Any]:
    """Return one consistent, secret-free snapshot of operator-visible facts."""

    with controller.decision():
        allowed, dispatch_reason = controller.dispatch_allowed()
        subprocess_handles = _subprocess_handles(controller)
        rows = controller.store.query(
            "SELECT * FROM work_items WHERE is_root=1 ORDER BY created_at,rowid"
        )
        items = [
            _work_item(
                controller,
                row,
                include_detail=row["id"] == detail_id,
                subprocess_handles=subprocess_handles,
            )
            for row in rows
        ]
        workers = []
        registered = controller.cfg.workers
        observed = {
            row["id"]: row
            for row in controller.store.query(
                "SELECT id,capabilities,last_heartbeat,busy,telemetry_json FROM workers ORDER BY id"
            )
        }
        for worker_id in sorted(set(registered) | set(observed)):
            configured = registered.get(worker_id, {})
            row = observed.get(worker_id)
            capabilities = _json(row["capabilities"], []) if row else []
            lease_seconds = configured.get("lease_seconds", 30)
            last_heartbeat = row["last_heartbeat"] if row else None
            busy = bool(row["busy"]) if row else False
            fresh = _recent(last_heartbeat, max(30, lease_seconds * 2))
            active = controller.store.one(
                """SELECT a.id attempt_id,a.status,a.job_id,j.kind,j.work_item_id,a.started_at,
                a.deadline,a.route_id,a.workspace,w.spent_cents,w.reserved_cents,
                w.spending_ceiling_cents FROM attempts a JOIN jobs j ON j.id=a.job_id
                JOIN work_items w ON w.id=j.work_item_id
                WHERE a.worker_id=? AND a.status IN ('leased','running','cancelling')
                ORDER BY a.started_at DESC LIMIT 1""",
                (worker_id,),
            )
            active_view = dict(active) if active else None
            if active_view:
                assert active is not None
                checkpoint = controller.store.one(
                    "SELECT id,created_at,detail_json FROM attempt_checkpoints "
                    "WHERE attempt_id=? ORDER BY sequence DESC LIMIT 1",
                    (active["attempt_id"],),
                )
                progress = controller.store.one(
                    "SELECT created_at,payload_json FROM task_events WHERE attempt_id=? "
                    "ORDER BY created_at DESC,rowid DESC LIMIT 1",
                    (active["attempt_id"],),
                )
                last_check = controller.store.one(
                    """SELECT a.ended_at,a.status FROM attempts a JOIN jobs j ON j.id=a.job_id
                    WHERE j.work_item_id=? AND j.kind='check' AND a.ended_at IS NOT NULL
                    ORDER BY a.ended_at DESC LIMIT 1""",
                    (active["work_item_id"],),
                )
                active_view.update(
                    current_task=_json(progress["payload_json"], {})
                    if progress
                    else {},
                    last_progress_at=progress["created_at"] if progress else None,
                    last_checkpoint={
                        "id": checkpoint["id"],
                        "at": checkpoint["created_at"],
                        "detail": _json(checkpoint["detail_json"], {}),
                    }
                    if checkpoint
                    else None,
                    last_completed_check=dict(last_check) if last_check else None,
                    remaining_seconds=max(
                        0,
                        int(
                            (
                                datetime.fromisoformat(active["deadline"])
                                - datetime.now(UTC)
                            ).total_seconds()
                        ),
                    ),
                    remaining_cents=max(
                        0,
                        active["spending_ceiling_cents"]
                        - active["spent_cents"]
                        - active["reserved_cents"],
                    ),
                )
                handle = subprocess_handles.get(active["attempt_id"])
                if handle:
                    active_view["subprocess"] = handle
            telemetry = _json(row["telemetry_json"], {}) if row else {}
            workers.append(
                {
                    "id": worker_id,
                    "status": "busy"
                    if fresh and busy
                    else "ready"
                    if fresh
                    else "offline",
                    "last_heartbeat": last_heartbeat,
                    "age": _age(last_heartbeat),
                    "capabilities": capabilities,
                    "labels": configured.get("labels", []),
                    "exclusive_labels": configured.get("exclusive_labels", []),
                    "max_parallel": configured.get("max_parallel", 1),
                    "active_count": (
                        controller.store.one(
                            """SELECT COUNT(*) n FROM attempts WHERE worker_id=?
                        AND status IN ('leased','running','cancelling')""",
                            (worker_id,),
                        )
                        or {"n": 0}
                    )["n"],
                    "load": telemetry.get("load"),
                    "free_gb": telemetry.get("free_gb"),
                    "pressure": telemetry.get("pressure", "healthy"),
                    "shed_to": telemetry.get("shed_to"),
                    "max_load": configured.get("max_load"),
                    "soft_load": configured.get("soft_load"),
                    "min_free_gb": configured.get("min_free_gb"),
                    "environments": configured.get("environments", []),
                    "lease_seconds": lease_seconds,
                    "active": active_view,
                    "recent": [
                        dict(recent)
                        for recent in controller.store.query(
                            """SELECT a.status,a.ended_at,a.error,j.kind,w.title,
                            w.external_id FROM attempts a JOIN jobs j ON j.id=a.job_id
                            JOIN work_items w ON w.id=j.work_item_id
                            WHERE a.worker_id=? AND a.ended_at IS NOT NULL
                            ORDER BY a.ended_at DESC LIMIT 5""",
                            (worker_id,),
                        )
                    ],
                }
            )
        routes = [_safe_route(route) for route in controller.cfg.routes.values()]
        timezone = ZoneInfo(
            controller.cfg.windows[0].timezone if controller.cfg.windows else "UTC"
        )
        releases = []
        for release in controller.store.query(
            "SELECT * FROM releases ORDER BY created_at DESC LIMIT 50"
        ):
            release_pipeline = controller._pipeline_of(release).releases[
                release["kind"]
            ]
            stages = {
                stage["stage"]: stage
                for stage in controller.store.query(
                    "SELECT * FROM release_stages WHERE release_id=? ORDER BY rowid",
                    (release["id"],),
                )
            }
            stage_views = []
            for name in RELEASE_STAGES:
                stage = stages.get(name)
                stage_views.append(
                    {
                        "name": name,
                        "status": stage["status"] if stage else "not_applicable",
                        "runner": stage["runner"] if stage else None,
                        "started_at": stage["started_at"] if stage else None,
                        "ended_at": stage["ended_at"] if stage else None,
                        "seconds": stage["seconds"] if stage else None,
                        "evidence": _json(stage["evidence_json"], {})
                        if stage and release["id"] == release_id
                        else {},
                    }
                )
            releases.append(
                {
                    "id": release["id"],
                    "repo": release["repo"],
                    "kind": release["kind"],
                    "version": release["version"],
                    "status": release["status"],
                    "commit_sha": release["commit_sha"],
                    "package_digest": release["package_digest"],
                    "roots": _json(release["roots_json"], []),
                    "rollback_of": release["rollback_of"],
                    "can_rollback": release["status"] == "released",
                    "stages": stage_views,
                    "approvals": [
                        dict(item)
                        for item in controller.store.query(
                            "SELECT gate,actor,at,digest FROM release_approvals WHERE release_id=?",
                            (release["id"],),
                        )
                    ],
                    "confirmations": [
                        dict(item)
                        for item in controller.store.query(
                            "SELECT item,actor,at,evidence FROM release_confirmations WHERE release_id=?",
                            (release["id"],),
                        )
                    ],
                    "manual_remaining": sorted(
                        set(release_pipeline.stages["verify"].manual)
                        - {
                            item["item"]
                            for item in controller.store.query(
                                "SELECT item FROM release_confirmations WHERE release_id=?",
                                (release["id"],),
                            )
                        }
                    ),
                    "next": controller._next_step_text(release),
                }
            )
        disk = controller.disk_usage()
        disk["blocker"] = controller.disk_blocker()
        try:
            capacity_blockers = controller._worker_capacity_blockers()
        except Exception:
            capacity_blockers = []
        return {
            "schema": 1,
            "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "project": {
                "id": controller.cfg.project_id,
                "name": controller.cfg.project_name,
                "repositories": controller.cfg.repositories,
                "config": str(controller.cfg.source_path),
                "digest": controller.cfg.digest,
            },
            "dispatch": {
                "allowed": allowed,
                "reason": dispatch_reason,
                "pause": controller.store.get_op("pause"),
                "drain": controller.store.get_op("drain"),
                "capacity_blockers": capacity_blockers,
            },
            "items": items,
            "releases": releases,
            "done_today": sum(
                item["status"] == "accepted"
                and _accepted_today(item["accepted_at"], timezone)
                for item in items
            ),
            "workers": workers,
            "hosted_runners": [
                {"id": name, **runner}
                for name, runner in sorted(controller.cfg.runners.items())
                if runner.get("kind") in {"gha", "blacksmith"}
            ],
            "disk": disk,
            "metrics": {
                "spent_cents": sum(item["spent_cents"] for item in items),
                "active_runs": sum(item["lane"] == "running" for item in items),
            },
            "settings": {
                "routes": routes,
                "role_routes": controller.cfg.role_routes,
                "environments": controller.cfg.environments,
                "workers": controller.cfg.workers,
                "repositories": controller.cfg.repositories,
                "budgets": controller.cfg.budgets,
                "windows": [window.__dict__ for window in controller.cfg.windows],
                "people": controller.cfg.humans,
                "task_supervisor": controller.cfg.task_supervisor,
                "subprocess": controller.subprocess_backend_status(),
                "continuation": {
                    "max_resumes": controller.cfg.max_resumes,
                    "max_repairs": controller.cfg.max_repairs,
                    "max_plan_revisions": controller.cfg.max_plan_revisions,
                },
            },
        }
