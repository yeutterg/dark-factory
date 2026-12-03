"""One operator command table shared by the CLI and the authenticated API.

Shared commands accept the same parameters and return the same JSON result
whether they run locally or through ``/operator``. Commands that need the local
process (state files, workers, servers) are listed in LOCAL_ONLY and are never
reachable through the API.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from dark_factory.controller import Controller, ControllerError


def _compact(result: Any) -> tuple[str | None, int]:
    return (None if result is None else json.dumps(result)), 0


def _pretty(result: Any) -> tuple[str | None, int]:
    return json.dumps(result, indent=2), 0


@dataclass(frozen=True)
class OperatorCommand:
    name: str
    handler: Callable[[Controller, dict[str, Any], str], Any]
    # Parameter names the command reads; the CLI builds them from its arguments.
    params: tuple[str, ...] = ()
    # How the CLI prints a result: (text or None, exit code).
    render: Callable[[Any], tuple[str | None, int]] = field(default=_compact)
    # Code-host writes use controller credentials and stay a local CLI action.
    api: bool = True
    # A contributor credential may run this; it never approves, accepts or configures.
    contributor: bool = False


def _plan(ctrl: Controller, p: dict[str, Any], actor: str) -> dict[str, Any]:
    graph = ctrl.start_planning(p.get("work_item_id"), actor)
    return {"jobs": [job.job_id for job in graph.jobs]}


def _task_add(ctrl: Controller, p: dict[str, Any], actor: str) -> dict[str, Any]:
    result = ctrl.add_task(
        p["work_item_id"],
        p["title"],
        p["owner_kind"],
        actor,
        p.get("expected_revision"),
        p.get("description", ""),
        p.get("idempotency_key"),
    )
    if p["owner_kind"] == "agent":
        result["reconciliation"] = ctrl.reconcile_task_events(p["work_item_id"], actor)
    return result


def _task_import(ctrl: Controller, p: dict[str, Any], actor: str) -> dict[str, Any]:
    result = ctrl.import_tasks(p["work_item_id"], actor, p.get("expected_revision"))
    if result["added"]:
        result["reconciliation"] = ctrl.reconcile_task_events(p["work_item_id"], actor)
    return result


def _metrics(ctrl: Controller) -> dict[str, Any]:
    from dark_factory.metrics import stage_metrics

    return stage_metrics(ctrl.store)


COMMANDS: dict[str, OperatorCommand] = {
    command.name: command
    for command in (
        OperatorCommand("status", lambda c, p, a: c.status(), render=_pretty),
        OperatorCommand(
            "discover", lambda c, p, a: c.discover_issues(), render=_pretty
        ),
        OperatorCommand(
            "intake",
            lambda c, p, a: {"ids": c.intake_issues(p["issues"], a)},
            ("issues",),
        ),
        OperatorCommand("plan", _plan, ("work_item_id",)),
        OperatorCommand(
            "answer",
            lambda c, p, a: c.answer(p["work_item_id"], p["message"], a),
            ("work_item_id", "message"),
            render=_pretty,
        ),
        OperatorCommand(
            "proposal",
            lambda c, p, a: c.proposal(p.get("work_item_id"), p.get("version")),
            ("work_item_id", "version"),
            render=_pretty,
        ),
        OperatorCommand(
            "handoff",
            lambda c, p, a: c.handoff(p["work_item_id"], p.get("version")),
            ("work_item_id", "version"),
            render=lambda result: (result["markdown"].rstrip("\n"), 0),
            contributor=True,
        ),
        OperatorCommand(
            "approve",
            lambda c, p, a: {
                "digest": c.approve(
                    p.get("work_item_id"),
                    a,
                    json.loads(p["route_overrides"])
                    if isinstance(p.get("route_overrides"), str)
                    and p.get("route_overrides")
                    else p.get("route_overrides"),
                )
            },
            ("work_item_id", "route_overrides"),
        ),
        OperatorCommand(
            "reject",
            lambda c, p, a: c.reject(
                p.get("work_item_id"), a, p.get("reason", "rejected")
            ),
            ("work_item_id", "reason"),
        ),
        OperatorCommand(
            "review",
            lambda c, p, a: c.review_packet(p.get("work_item_id")),
            ("work_item_id",),
        ),
        OperatorCommand(
            "manual-gate",
            lambda c, p, a: c.record_manual_gate(
                p.get("work_item_id"),
                p["name"],
                p["candidate"],
                a,
                p["evidence"],
                p.get("passed", True),
            ),
            ("work_item_id", "name", "candidate", "evidence", "passed"),
        ),
        OperatorCommand(
            "task-add",
            _task_add,
            (
                "work_item_id",
                "title",
                "owner_kind",
                "expected_revision",
                "description",
                "idempotency_key",
            ),
            render=_pretty,
        ),
        OperatorCommand(
            "task-update",
            lambda c, p, a: c.update_task(
                p["work_item_id"],
                p["task_id"],
                a,
                p["expected_revision"],
                title=p.get("title"),
                priority=p.get("priority"),
                depends_on=p.get("depends_on"),
            ),
            (
                "work_item_id",
                "task_id",
                "expected_revision",
                "title",
                "priority",
                "depends_on",
            ),
            render=_pretty,
        ),
        OperatorCommand(
            "task-complete",
            lambda c, p, a: c.complete_task(
                p["work_item_id"],
                p["task_id"],
                a,
                p["expected_revision"],
                p.get("evidence", ""),
            ),
            ("work_item_id", "task_id", "expected_revision", "evidence"),
            render=_pretty,
        ),
        OperatorCommand(
            "task-reopen",
            lambda c, p, a: c.reopen_task(
                p["work_item_id"], p["task_id"], a, p["expected_revision"], p["reason"]
            ),
            ("work_item_id", "task_id", "expected_revision", "reason"),
            render=_pretty,
        ),
        OperatorCommand(
            "task-export",
            lambda c, p, a: c.export_tasks(p["work_item_id"]),
            ("work_item_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "task-import",
            _task_import,
            ("work_item_id", "expected_revision"),
            render=_pretty,
        ),
        OperatorCommand(
            "task-supervisor-apply",
            lambda c, p, a: c.apply_supervisor_response(
                p["work_item_id"], p["payload"], a
            ),
            ("work_item_id", "payload"),
            render=_pretty,
        ),
        OperatorCommand(
            "task-reconcile",
            lambda c, p, a: c.reconcile_task_events(p["work_item_id"], a),
            ("work_item_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "work-routes",
            lambda c, p, a: c.work_routes(a),
            (),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-start",
            lambda c, p, a: c.work_start(
                p["repo"],
                p["number"],
                a,
                p.get("title") or "",
                p.get("body") or "",
                p.get("execution_mode") or "external",
                local=bool(p.get("local", False)),
            ),
            ("repo", "number", "title", "body", "execution_mode", "local"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-plan",
            lambda c, p, a: c.work_plan(
                p["work_item_id"],
                a,
                json.loads(p["proposal"])
                if isinstance(p.get("proposal"), str) and p.get("proposal")
                else p.get("proposal")
                if isinstance(p.get("proposal"), dict)
                else None,
                execution_mode=p.get("execution_mode"),
                route_overrides=json.loads(p["route_overrides"])
                if isinstance(p.get("route_overrides"), str)
                and p.get("route_overrides")
                else p.get("route_overrides"),
            ),
            ("work_item_id", "proposal", "execution_mode", "route_overrides"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-checkout",
            lambda c, p, a: c.work_checkout(p["work_item_id"], a),
            ("work_item_id",),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-submit",
            lambda c, p, a: c.work_submit(p["work_item_id"], a, p.get("bundle")),
            ("work_item_id", "bundle"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-status",
            lambda c, p, a: c.work_status(p["work_item_id"], a),
            ("work_item_id",),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-next",
            lambda c, p, a: c.work_next(p.get("work_item_id"), a),
            ("work_item_id",),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-wait",
            lambda c, p, a: c.work_wait(
                p["work_item_id"],
                a,
                p.get("until_states"),
                p.get("timeout_seconds", 30),
            ),
            ("work_item_id", "until_states", "timeout_seconds"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-review-bundle",
            lambda c, p, a: c.work_review_bundle(p["work_item_id"], a),
            ("work_item_id",),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "work-feedback",
            lambda c, p, a: c.work_feedback(
                p["work_item_id"],
                a,
                json.loads(p["findings"])
                if isinstance(p.get("findings"), str)
                else p["findings"],
            ),
            ("work_item_id", "findings"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "release-start",
            lambda c, p, a: c.release_start(
                p["repo"], p["kind"], a, p.get("ref"), p.get("version")
            ),
            ("repo", "kind", "ref", "version"),
            render=_pretty,
        ),
        OperatorCommand(
            "release-run",
            lambda c, p, a: c.release_run_stage(p["release_id"], a),
            ("release_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "release-approve",
            lambda c, p, a: c.release_approve(
                p["release_id"], p["gate"], a, asynchronous=True
            ),
            ("release_id", "gate"),
            render=_pretty,
        ),
        OperatorCommand(
            "release-confirm",
            lambda c, p, a: c.release_confirm(
                p["release_id"], p["item"], a, p.get("evidence") or ""
            ),
            ("release_id", "item", "evidence"),
            render=_pretty,
        ),
        OperatorCommand(
            "release-rollback",
            lambda c, p, a: c.release_rollback(p["release_id"], a),
            ("release_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "release-retry",
            lambda c, p, a: c.release_retry(p["release_id"], a),
            ("release_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "release-cancel",
            lambda c, p, a: c.release_cancel(p["release_id"], a),
            ("release_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "release-status",
            lambda c, p, a: c.release_status(p["release_id"]),
            ("release_id",),
            render=_pretty,
        ),
        OperatorCommand(
            "release-list", lambda c, p, a: c.release_list(), render=_pretty
        ),
        OperatorCommand("metrics", lambda c, p, a: _metrics(c), render=_pretty),
        OperatorCommand(
            "completeness-report",
            lambda c, p, a: c.completeness_report(),
            render=_pretty,
        ),
        OperatorCommand(
            "quality-run",
            lambda c, p, a: c.quality_tick(a, force=True, only_repo=p.get("repo")),
            ("repo",),
            render=_pretty,
        ),
        OperatorCommand(
            "quality-status",
            lambda c, p, a: c.quality_status(p.get("repo")),
            ("repo",),
            render=_pretty,
        ),
        OperatorCommand(
            "quality-pattern-approve",
            lambda c, p, a: c.quality_pattern_approve(p["pattern_id"], a),
            ("pattern_id",),
            render=_pretty,
        ),
        OperatorCommand("disk", lambda c, p, a: c.disk_usage(), render=_pretty),
        OperatorCommand("gc", lambda c, p, a: c.sweep_resources(a), render=_pretty),
        OperatorCommand(
            "abandon-action",
            lambda c, p, a: c.abandon_action(p["work_item_id"], p["reason"], a),
            ("work_item_id", "reason"),
            render=_pretty,
        ),
        OperatorCommand(
            "create-pr",
            lambda c, p, a: c.external_action(
                p.get("work_item_id"), "create_pr", p["payload"], a
            ),
            ("work_item_id", "payload"),
            render=_pretty,
            api=False,
        ),
        OperatorCommand(
            "pr-evidence",
            lambda c, p, a: c.read_pr_evidence(
                p.get("work_item_id"), p.get("number"), a
            ),
            ("work_item_id", "number"),
            render=_pretty,
        ),
        OperatorCommand(
            "accept",
            lambda c, p, a: c.accept(
                p.get("work_item_id"),
                a,
                allow_pending_reviews=p.get("allow_pending_reviews", True),
            ),
            ("work_item_id", "allow_pending_reviews"),
        ),
        OperatorCommand(
            "continue-work",
            lambda c, p, a: c.continue_work(p.get("work_item_id"), a),
            ("work_item_id",),
        ),
        OperatorCommand(
            "stop-work",
            lambda c, p, a: c.stop_work(
                p.get("work_item_id"),
                a,
                p.get("reason") or "stopped after an interruption",
            ),
            ("work_item_id", "reason"),
        ),
        OperatorCommand("pause", lambda c, p, a: c.pause(a)),
        OperatorCommand("resume", lambda c, p, a: c.resume(a)),
        OperatorCommand("drain", lambda c, p, a: c.drain(a)),
        OperatorCommand("undrain", lambda c, p, a: c.undrain(a)),
        OperatorCommand(
            "cancel", lambda c, p, a: c.cancel_job(p["job_id"], a), ("job_id",)
        ),
        OperatorCommand("cleanup", lambda c, p, a: {"cleaned": c.cleanup(a)}),
        OperatorCommand("recover", lambda c, p, a: {"recovered": c.recover(a)}),
        OperatorCommand(
            "reload",
            lambda c, p, a: {"reloaded": c.reload(a)},
            render=lambda result: (None, 0 if result["reloaded"] else 2),
        ),
        OperatorCommand(
            "subprocess-backend",
            lambda c, p, a: (
                c.set_subprocess_backend(p["backend"], a)
                if p.get("backend")
                else c.subprocess_backend_status()
            ),
            ("backend",),
            render=_pretty,
        ),
        OperatorCommand(
            "ui-open",
            lambda c, p, a: c.ui_open(
                p.get("mode", "tui"),
                p.get("work_item_id"),
                p.get("backend"),
                a,
            ),
            ("mode", "work_item_id", "backend"),
            render=_pretty,
            contributor=True,
        ),
        OperatorCommand(
            "intervene",
            lambda c, p, a: c.intervene(
                p["work_item_id"],
                p["message"],
                a,
                attempt_id=p.get("attempt_id"),
            ),
            ("work_item_id", "message", "attempt_id"),
            render=_pretty,
        ),
    )
}

# Commands that act on the local process or filesystem and therefore never
# travel through the operator API.
LOCAL_ONLY = frozenset(
    {
        "preflight",  # Reads configuration without opening controller state.
        "definition-validate",  # Reads an inert definition tree without state.
        "pipeline-validate",  # Reads a repository's pipeline from git without state.
        "init-repo",  # Writes files into a local repository.
        "init-machine",  # Writes machine-level defaults and login inheritance modes.
        "init-profile",  # Writes an isolated local factory.toml profile.
        "init-worker",  # Writes an outbound worker profile and token file.
        "improve",  # Reads local evidence; performs no external action.
        "eval-capture",  # Exports a local verified history fixture.
        "eval-run",  # Runs an offline local golden suite.
        "eval-report",  # Reads local eval history.
        "execution-worker",  # Separate outbound worker process.
        "runner",  # Ergonomic alias for the outbound worker process.
        "mcp",  # Contributor-scoped stdio bridge to the operator API.
        "adapter",  # JSON command adapters invoked by the controller.
        "restore",  # Writes a new state directory.
        "backup",  # Copies the owned state directory.
        "run-worker",  # Runs jobs in this process.
        "serve",  # Starts the API itself.
        "tui",  # Local terminal application; may use the remote operator API.
        "demo",  # Simulation loop in this process.
    }
)


def run(controller: Controller, name: str, params: dict[str, Any], actor: str) -> Any:
    command = COMMANDS.get(name)
    if command is None:
        raise ControllerError("unsupported operator command")
    return command.handler(controller, params, actor or "operator")
