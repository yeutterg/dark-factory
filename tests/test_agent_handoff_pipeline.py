"""Tests for the agent-handoff multi-model pipeline specification."""

from __future__ import annotations

import io
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_external_work import a_plan, build
from test_loop import cfg_for

from dark_factory.adapters.git.fake_host import FakeCodeHost
from dark_factory.config import ConfigError, parse_toml_bytes
from dark_factory.control.review import collect_unresolved_findings
from dark_factory.controller import ControllerError
from dark_factory.mcp import definitions
from dark_factory.mcp import serve as mcp_serve
from dark_factory.worker import Worker


def _add_alt_routes(cfg):
    base_coder = cfg.routes[cfg.role_routes["coder"]]
    cfg.routes["alt-coder"] = replace(
        base_coder,
        id="alt-coder",
        model="fake-coder-v2",
        max_cents=150,
    )
    cfg.routes["alt-remediator"] = replace(
        base_coder,
        id="alt-remediator",
        model="fake-remediator-v1",
        max_cents=100,
    )
    return cfg


def test_factory_handoff_mode_executes_without_work_submit(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    try:
        actor = "contributor:agy-main"
        started = ctrl.work_start(
            cfg.repositories[0],
            11,
            actor,
            "Implement via factory",
            "Body",
            execution_mode="factory",
        )
        wid = started["work_item_id"]
        assert started["execution_mode"] == "factory"
        assert started["awaiting_submission"] is False

        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        assert ctrl.work_status(wid, actor)["status"] == "awaiting_approval"

        ctrl.approve(wid, "human-tester")
        ran = worker.run_loop()
        assert ran >= 3  # implement, check, review

        status = ctrl.work_status(wid, actor)
        assert status["status"] == "awaiting_review"
        assert status["awaiting_submission"] is False
        assert status["candidate"]

        bundle = ctrl.work_review_bundle(wid, actor)
        assert bundle["ready_for_review"] is True
        assert bundle["candidate_sha"] == status["candidate"]
        assert bundle["execution_mode"] == "factory"
        assert bundle["diff"]
        assert len(bundle["check_results"]) >= 1
    finally:
        store.close()


def test_route_catalog_and_overrides_are_validated_and_pinned(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    try:
        catalog = ctrl.work_routes("contributor:agy-main")
        assert "coder" in catalog["roles"]
        coder_ids = {r["route_id"] for r in catalog["roles"]["coder"]}
        assert {"alt-coder", cfg.role_routes["coder"]} <= coder_ids
        # No credentials or filesystem paths exposed.
        for items in catalog["roles"].values():
            for item in items:
                assert "auth_env" not in item
                assert "environment" not in item

        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0], 12, actor, "Route test", "", execution_mode="factory"
        )["work_item_id"]

        with pytest.raises(ControllerError, match="unknown or unapproved route"):
            ctrl.work_plan(
                wid, actor, a_plan(), route_overrides={"coder": "rogue-model"}
            )

        planned = ctrl.work_plan(
            wid,
            actor,
            a_plan(),
            route_overrides={"coder": "alt-coder", "remediator": "alt-remediator"},
        )
        assert planned["route_overrides"] == {
            "coder": "alt-coder",
            "remediator": "alt-remediator",
        }
        assert planned["effective_routes"]["coder"] == "alt-coder"
        assert planned["effective_routes"]["remediator"] == "alt-remediator"

        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        # Operator can still override before approval.
        ctrl.approve(
            wid,
            "human-tester",
            route_overrides={
                "coder": cfg.role_routes["coder"],
                "remediator": "alt-remediator",
            },
        )
        worker.run_loop()
        implement_attempt = store.one(
            "SELECT route_id FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.kind='implement'"
        )
        assert implement_attempt["route_id"] == cfg.role_routes["coder"]
    finally:
        store.close()


def test_require_distinct_reviewer_model_rejects_same_model_override(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    try:
        base_coder = cfg.routes[cfg.role_routes["coder"]]
        cfg.routes["same-model-reviewer"] = replace(
            base_coder,
            id="same-model-reviewer",
            role="reviewer",
            harness="codex",
            account_kind="subscription",
            auth_env="TEST_CODEX_AUTH",
            max_cents=100,
        )
        cfg.raw["operators"] = {
            **cfg.raw.get("operators", {}),
            "require_distinct_reviewer_model": True,
        }
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            13,
            actor,
            "Distinct model",
            "",
            execution_mode="factory",
        )["work_item_id"]
        with pytest.raises(ControllerError, match="distinct model"):
            ctrl.work_plan(
                wid,
                actor,
                a_plan(),
                route_overrides={"reviewer": "same-model-reviewer"},
            )
    finally:
        store.close()


def test_collect_unresolved_findings_filters_by_sha_resolved_and_author():
    sha = "a" * 40
    evidence = {
        "head_sha": sha,
        "review_comments": [
            {
                "id": 101,
                "author": "cursor-bugbot",
                "commit_id": sha,
                "path": "app.py",
                "line": 12,
                "body": "Null dereference possible",
                "resolved": False,
            },
            {
                "id": 102,
                "author": "devin-ai-integration",
                "commit_id": sha,
                "path": "app.py",
                "line": 20,
                "body": "Already fixed",
                "resolved": True,
            },
            {
                "id": 103,
                "author": "random-user",
                "commit_id": sha,
                "path": "app.py",
                "line": 5,
                "body": "Nit",
                "resolved": False,
            },
            {
                "id": 104,
                "author": "cursor-bugbot",
                "commit_id": "b" * 40,
                "path": "app.py",
                "line": 9,
                "body": "Stale commit finding",
                "resolved": False,
            },
        ],
    }
    findings = collect_unresolved_findings(
        evidence, sha, required_reviewers=["cursor-bugbot", "devin-ai-integration"]
    )
    assert len(findings) == 1
    assert findings[0]["thread_id"] == "101"
    assert findings[0]["author"] == "cursor-bugbot"


def test_bounded_remediation_and_feedback_loop(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 1,
        "default_route": "alt-remediator",
        "required_reviewers": ["cursor-bugbot"],
    }
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            14,
            actor,
            "Remediation loop",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop()

        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"

        # Main agent submits structured feedback -> triggers 1 bounded remediation pass.
        status = ctrl.work_feedback(
            wid,
            actor,
            [
                {
                    "thread_id": "t-1",
                    "path": "message.py",
                    "line": 1,
                    "body": "Add docstring",
                }
            ],
        )
        assert status["status"] == "running"
        worker.run_loop()

        bundle = ctrl.work_review_bundle(wid, actor)
        assert bundle["status"] == "awaiting_review"
        assert len(bundle["remediation_log"]) == 1
        assert bundle["remediation_log"][0]["status"] == "succeeded"
        rem_attempt = store.one(
            "SELECT route_id FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.kind='remediate'"
        )
        assert rem_attempt["route_id"] == "alt-remediator"

        # Second pass is blocked by max_passes = 1.
        with pytest.raises(ControllerError, match="remediation pass limit"):
            ctrl.work_feedback(wid, actor, ["Another nit"])
    finally:
        store.close()


def test_fake_host_allows_fast_forward_branch_update():
    host = FakeCodeHost()
    sha1 = "a" * 40
    sha2 = "b" * 40
    host.handle(
        {
            "contract_version": 1,
            "request_id": "r1",
            "operation": "push_branch",
            "input": {"repo": "o/r", "branch": "dark-factory/work/1", "head_sha": sha1},
        }
    )
    host.handle(
        {
            "contract_version": 1,
            "request_id": "r2",
            "operation": "create_pr",
            "input": {
                "repo": "o/r",
                "head": "dark-factory/work/1",
                "base": "main",
                "head_sha": sha1,
                "title": "Test",
            },
        }
    )
    # Without parent_sha, overwrite is refused.
    with pytest.raises(Exception, match="refusing to overwrite"):
        host.handle(
            {
                "contract_version": 1,
                "request_id": "r3",
                "operation": "push_branch",
                "input": {
                    "repo": "o/r",
                    "branch": "dark-factory/work/1",
                    "head_sha": sha2,
                },
            }
        )
    # With matching parent_sha, PR head updates cleanly.
    host.handle(
        {
            "contract_version": 1,
            "request_id": "r4",
            "operation": "push_branch",
            "input": {
                "repo": "o/r",
                "branch": "dark-factory/work/1",
                "head_sha": sha2,
                "parent_sha": sha1,
            },
        }
    )
    assert host.prs["o/r"][0]["head_sha"] == sha2


def test_mcp_exposes_handoff_tools_and_blocks_operator_actions(tmp_path, monkeypatch):
    cfg, store, ctrl = build(tmp_path)
    try:
        names = {tool["name"] for tool in definitions()}
        assert {
            "work_routes",
            "work_start",
            "work_plan",
            "work_wait",
            "work_review_bundle",
            "work_feedback",
            "work_status",
            "work_checkout",
            "work_submit",
        } <= names
        assert "approve" not in names
        assert "accept" not in names

        class _Transport:
            def command(self, name, payload, actor):
                from dark_factory.operator_commands import COMMANDS

                return COMMANDS[name].handler(ctrl, payload, actor)

        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "work_routes", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "approve", "arguments": {"work_item_id": "wi_1"}},
            },
        ]
        monkeypatch.setattr(
            sys, "stdin", io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        )
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        mcp_serve(_Transport(), actor="contributor:mcp-test")
        responses = [json.loads(line) for line in out.getvalue().splitlines()]
        assert "result" in responses[0]
        assert "roles" in responses[0]["result"]["structuredContent"]
        assert "error" in responses[1]
    finally:
        store.close()


def test_remediation_config_validation(tmp_path):
    cfg = cfg_for(tmp_path / "state")
    raw_text = Path(cfg.source_path).read_text()
    bad_passes = raw_text + "\n[remediation]\nenabled = true\nmax_passes = 9\n"
    with pytest.raises(ConfigError, match="max_passes"):
        parse_toml_bytes(bad_passes.encode(), cfg.source_path)

    bad_route = (
        raw_text + '\n[remediation]\nenabled = true\ndefault_route = "missing"\n'
    )
    with pytest.raises(ConfigError, match="default_route"):
        parse_toml_bytes(bad_route.encode(), cfg.source_path)


def test_remediation_noop_preserves_candidate_and_accepts(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "default_route": "alt-remediator",
    }
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            15,
            actor,
            "No-op remediation",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop()

        sha_before = ctrl.work_status(wid, actor)["candidate"]
        ctrl.work_feedback(wid, actor, ["False positive nit"])
        worker.run_loop()

        # FakeHarness wrote identical message.py -> workspace is clean -> no empty commit.
        sha_after = ctrl.work_status(wid, actor)["candidate"]
        assert sha_after == sha_before
        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"

        # Remediator received a non-empty prompt.
        rem_attempt = store.one(
            "SELECT a.id FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.kind='remediate'"
        )
        assert (
            cfg.state_dir / "archives" / rem_attempt["id"] / "result.json"
        ).is_file()

        # Accept succeeds cleanly because candidate SHA and review evidence stayed intact.
        ctrl.record_manual_gate(
            wid, "Inspect candidate diff", sha_after, "human-tester", "ok"
        )
        ctrl.accept(wid, "human-tester")
        assert ctrl.work_status(wid, actor)["status"] == "accepted"
    finally:
        store.close()


def test_remediation_policy_pinned_at_approval_and_work_plan_is_atomic(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            16,
            actor,
            "Atomic work_plan",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        Worker(cfg, store, ctrl, "w").run_loop(2)
        ctrl.approve(wid, "human-tester")

        # Calling work_plan after approval fails and rolls back external_work updates.
        with pytest.raises(ControllerError, match="not eligible"):
            ctrl.work_plan(
                wid,
                actor,
                a_plan(),
                execution_mode="external",
                route_overrides={"coder": "alt-coder"},
            )
        ext = store.one("SELECT * FROM external_work WHERE root_id=?", (wid,))
        assert ext["execution_mode"] == "factory"
        assert json.loads(ext["requested_routes_json"]) == {}

        # Mutating remediation config post-approval invalidates _approval_current.
        root = store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        assert ctrl._approval_current(root) is True
        cfg.raw["remediation"] = {"enabled": True, "max_passes": 5}
        assert ctrl._approval_current(root) is False
    finally:
        store.close()
