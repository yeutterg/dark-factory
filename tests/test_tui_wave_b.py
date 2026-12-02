"""Tests for TUI Wave B: replan, local work modal, worker pressure/telemetry, remediation, and render polish."""

from __future__ import annotations

import asyncio
import json
from io import StringIO
from pathlib import Path

import pytest
from rich.console import Console
from test_distributed import deployment
from test_tui import FixtureTransport
from textual.widgets import Input, Static

from dark_factory.controller import Controller
from dark_factory.execution.service import ExecutionService
from dark_factory.store import Store
from dark_factory.ui import render as r
from dark_factory.ui import screens
from dark_factory.ui.app import DarkFactoryApp
from dark_factory.ui.projection import controller_projection
from dark_factory.ui.screens import (
    IssueScreen,
    LocalWorkModal,
    NewWorkScreen,
    OverviewScreen,
    WorkerScreen,
)


def _render_text(renderable) -> str:
    buf = StringIO()
    Console(file=buf, width=140, force_terminal=False).print(renderable)
    return buf.getvalue()


@pytest.mark.parametrize("status", ["rejected", "failed", "cancelled"])
def test_decide_replans_rejected_failed_and_cancelled_items(status):
    async def exercise() -> None:
        transport = FixtureTransport()
        item = transport.data["items"][0]
        item["status"] = status
        item["lane"] = "needs_you"
        assert any(label == "replan" for _k, label in r.decision_keys(item))
        app = DarkFactoryApp(transport, "greg")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
            await pilot.press("y")
            await pilot.pause()
            assert (
                "plan",
                {"work_item_id": item["id"]},
                "greg",
            ) in transport.commands

    asyncio.run(exercise())


def test_new_work_local_modal_submits_local_work_start_and_plan():
    async def exercise() -> None:
        transport = FixtureTransport()
        original_command = transport.command

        def custom_command(name, params, actor="operator"):
            if name == "work-start":
                transport.commands.append((name, params, actor))
                return {"work_item_id": "work_1"}
            return original_command(name, params, actor)

        transport.command = custom_command  # type: ignore[method-assign]
        app = DarkFactoryApp(transport, "greg")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("i")
            await pilot.pause()
            assert isinstance(app.screen, NewWorkScreen)
            await pilot.press("N")
            await pilot.pause()
            assert isinstance(app.screen, LocalWorkModal)
            app.screen.query_one("#local-title", Input).value = "Ad-hoc hardening"
            app.screen.query_one("#local-body", Input).value = "Add missing guard"
            await pilot.press("enter")
            await pilot.pause()
            assert any(
                name == "work-start"
                and params.get("local") is True
                and params.get("title") == "Ad-hoc hardening"
                and params.get("body") == "Add missing guard"
                for name, params, _actor in transport.commands
            )
            assert any(
                name == "work-plan" and params.get("work_item_id") == "work_1"
                for name, params, _actor in transport.commands
            )
            assert isinstance(app.screen, IssueScreen)

    asyncio.run(exercise())


def test_projection_and_tui_surface_worker_pressure_capacity_blockers_and_real_worker_screen(
    tmp_path, monkeypatch
):
    cfg = deployment(tmp_path, monkeypatch)
    cfg.workers["worker1"]["max_load"] = 1.0
    cfg.workers["worker1"]["soft_load"] = 0.6
    cfg.workers["worker2"]["max_load"] = 1.0
    cfg.workers["worker2"]["soft_load"] = 0.6
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        svc = ExecutionService(ctrl)
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            404,
            "contributor",
            title="Check telemetry",
            body="Verify pressure telemetry in projection",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        # worker2 heartbeats healthy before work starts (idle & ready to accept shed work)
        svc.claim(
            "worker2",
            "req-healthy",
            capacity={"load": 0.2, "free_gb": 50.0, "slots": 1},
        )
        ctrl.start_planning(wid, "operator")
        # worker1 polls pressured -> sheds cleanly to healthy idle worker2
        svc.claim(
            "worker1",
            "req-shed",
            capacity={"load": 0.75, "free_gb": 50.0, "slots": 1},
        )
        snap = controller_projection(ctrl, detail_id=wid)
        assert (
            snap["settings"]["continuation"]["max_plan_revisions"]
            == cfg.max_plan_revisions
        )
        w1 = next(w for w in snap["workers"] if w["id"] == "worker1")
        assert w1["pressure"] == "shedding"
        assert w1["shed_to"] == "worker2"
        assert w1["max_load"] == 1.0
        assert w1["soft_load"] == 0.6
        line = r.worker_line(w1, {}, 120).plain
        assert "0.75" in line and "shedding -> worker2" in line

        # Overloaded worker surfaces capacity_blockers on OverviewScreen
        svc.claim(
            "worker2",
            "req-overload-2",
            capacity={"load": 1.5, "free_gb": 50.0, "slots": 1},
        )
        svc.claim(
            "worker1",
            "req-overload-1",
            capacity={"load": 1.5, "free_gb": 50.0, "slots": 1},
        )
        snap2 = controller_projection(ctrl, detail_id=wid)
        assert snap2["dispatch"]["capacity_blockers"]
    finally:
        store.close()

    async def exercise_screens() -> None:
        transport = FixtureTransport()
        transport.data["dispatch"]["capacity_blockers"] = [
            "build-01: load 1.50 exceeds max_load 1.00"
        ]
        transport.data["workers"][0].update(
            load=0.75,
            free_gb=42.5,
            active_count=1,
            max_parallel=2,
            pressure="shedding",
            shed_to="build-02",
            labels=["linux", "gpu"],
            active={
                "attempt_id": "att_9",
                "status": "running",
                "job_id": "j1",
                "kind": "implement",
                "work_item_id": "work_1",
                "started_at": "2026-10-15T08:00:00+00:00",
                "deadline": "2026-10-15T09:00:00+00:00",
                "current_task": {"title": "Patch dispatch ordering"},
                "last_checkpoint": {"at": "2026-10-15T08:05:00+00:00"},
                "last_completed_check": {"status": "succeeded"},
                "remaining_seconds": 1800,
                "remaining_cents": 1250,
            },
        )
        app = DarkFactoryApp(transport, "greg")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            assert isinstance(app.screen, OverviewScreen)
            crumb_right = app.screen.query_one("#crumb").right.plain
            assert "load 1.50 exceeds max_load 1.00" in crumb_right
            app.show_worker("build-01")
            await pilot.pause()
            assert isinstance(app.screen, WorkerScreen)
            assert "dark-factory" in app.screen.query_one("#crumb").left.plain
            body = "\n".join(_render_text(w.content) for w in app.screen.query(Static))
            assert "Patch dispatch ordering" in body
            assert "$12.50" in body
            assert "shedding -> build-02" in body
            assert "archive + verify" not in body

    asyncio.run(exercise_screens())


def test_issue_screen_shows_remediation_auto_revision_subprocess_handle_and_feedback_prompt():
    assert r.VERB["remediate"] == "remediating"

    async def exercise() -> None:
        transport = FixtureTransport()
        transport.data["settings"]["continuation"] = {
            "max_resumes": 2,
            "max_repairs": 1,
            "max_plan_revisions": 2,
        }
        item = transport.data["items"][0]
        item.update(
            status="awaiting_review",
            plan_version=2,
            plan={
                "proposal": {
                    "why": "Harden TUI review visibility",
                    "what": "Show remediation and auto-revision info",
                }
            },
            audit=[
                {
                    "at": "2026-10-15T08:00:00+00:00",
                    "actor": "controller",
                    "action": "plan.auto_revise",
                    "payload_json": json.dumps(
                        {"from_version": 1, "findings": ["Bind AC-02 to a named test"]}
                    ),
                }
            ],
            packet={
                "manual_remaining": [],
                "external_remaining": [],
                "remediation": {"enabled": True, "max_passes": 2},
                "external_reviews": {
                    "review_phase": "pending",
                    "outstanding_reviewers": ["claude-reviewer"],
                    "unresolved_findings": ["Missing edge-case test"],
                },
            },
        )
        steps = item.setdefault(
            "steps",
            [
                {
                    "id": "0_plan_work_1_v2",
                    "name": "plan",
                    "kind": "plan",
                    "status": "succeeded",
                    "repair": False,
                    "role": "planner",
                    "checks": [],
                    "budget_cents": 150,
                    "timeout_seconds": 300,
                    "attempt_count": 1,
                    "spent_cents": 150,
                    "attempt_id": "att_1",
                    "attempt_status": "succeeded",
                    "worker_id": "build-01",
                    "route_id": "claude-code-planner",
                    "started_at": "2026-10-15T08:00:00+00:00",
                    "ended_at": "2026-10-15T08:01:00+00:00",
                    "deadline": "2026-10-15T08:05:00+00:00",
                    "error": None,
                }
            ],
        )
        steps[0]["subprocess"] = {
            "backend": "rex",
            "session": "Dark Factory",
            "target_id": "block:abc123",
        }
        app = DarkFactoryApp(transport, "greg")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, IssueScreen)
            activity = _render_text(
                app.screen.query_one("#issue-activity", Static).content
            )
            assert "rex · Dark Factory · block:abc123" in activity

            await pilot.press("2")
            await pilot.pause()
            plan_txt = _render_text(app.screen.query_one("#issue-plan", Static).content)
            assert "plan v2 / 3" in plan_txt
            assert "Bind AC-02 to a named test" in plan_txt

            await pilot.press("6")
            await pilot.pause()
            rev_txt = _render_text(
                app.screen.query_one("#issue-review", Static).content
            )
            assert "review phase: pending" in rev_txt
            assert "claude-reviewer" in rev_txt
            assert "Missing edge-case test" in rev_txt

            await pilot.press("f")
            await pilot.pause()
            app.screen.query_one("#prompt-input", Input).value = "Fix empty input guard"
            await pilot.press("enter")
            await pilot.pause()
            assert (
                "work-feedback",
                {"work_item_id": "work_1", "findings": ["Fix empty input guard"]},
                "greg",
            ) in transport.commands

    asyncio.run(exercise())


def test_dead_evidence_prompt_removed_and_only_active_tab_rendered():
    assert not hasattr(screens, "EvidencePrompt")

    async def exercise() -> None:
        transport = FixtureTransport()
        app = DarkFactoryApp(transport, "greg")
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, IssueScreen)
            # Initially on activity tab -> inactive plan tab was not rendered yet
            assert (
                _render_text(
                    app.screen.query_one("#issue-plan", Static).content
                ).strip()
                == ""
            )
            await pilot.press("2")
            await pilot.pause()
            assert (
                _render_text(
                    app.screen.query_one("#issue-plan", Static).content
                ).strip()
                != ""
            )

    asyncio.run(exercise())
