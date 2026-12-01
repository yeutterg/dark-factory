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


def _run_to_awaiting_review(
    cfg,
    store,
    ctrl,
    number,
    actor="contributor:agy-main",
    execution_mode="factory",
    route_overrides=None,
    worker_cls=Worker,
):
    wid = ctrl.work_start(
        cfg.repositories[0],
        number,
        actor,
        f"Issue {number}",
        "",
        execution_mode=execution_mode,
    )["work_item_id"]
    ctrl.work_plan(wid, actor, a_plan(), route_overrides=route_overrides)
    worker = worker_cls(cfg, store, ctrl, "w")
    worker.run_loop(2)
    ctrl.approve(wid, "human-tester")
    worker.run_loop()
    assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
    return wid, worker


def test_phase1_authority_opt_in_ownership_mode_and_route_rules(tmp_path):
    from dark_factory.execution.policy import selected_route

    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    try:
        actor = "contributor:agy-main"
        # Opt-in: work_feedback is rejected when remediation is disabled.
        wid, _ = _run_to_awaiting_review(cfg, store, ctrl, 21, actor=actor)
        with pytest.raises(ControllerError, match="remediation is disabled"):
            ctrl.work_feedback(wid, actor, ["Fix docstring"])

        # work_start cannot change an existing root's execution mode.
        with pytest.raises(ControllerError, match="execution mode"):
            ctrl.work_start(
                cfg.repositories[0],
                21,
                actor,
                "Issue 21",
                "",
                execution_mode="external",
            )

        # work_submit is refused on a factory-mode root.
        wid_factory = ctrl.work_start(
            cfg.repositories[0],
            22,
            actor,
            "Factory submit",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid_factory, actor, a_plan())
        Worker(cfg, store, ctrl, "w").run_loop(2)
        ctrl.approve(wid_factory, "human-tester")
        with pytest.raises(ControllerError, match="execution_mode is 'external'"):
            ctrl.work_submit(wid_factory, actor)
        Worker(cfg, store, ctrl, "w").run_loop()

        # approve rejects planner and critic overrides and preserves prior overrides.
        wid_ov = ctrl.work_start(
            cfg.repositories[0],
            23,
            actor,
            "Override test",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(
            wid_ov,
            actor,
            a_plan(),
            route_overrides={"remediator": "alt-remediator"},
        )
        Worker(cfg, store, ctrl, "w").run_loop(2)
        for completed in ("planner", "critic"):
            with pytest.raises(ControllerError, match=f"{completed} route cannot"):
                ctrl.approve(
                    wid_ov,
                    "human-tester",
                    route_overrides={completed: cfg.role_routes[completed]},
                )
        ctrl.approve(wid_ov, "human-tester", route_overrides={"coder": "alt-coder"})
        snap = json.loads(
            store.one("SELECT snapshot_json FROM work_items WHERE id=?", (wid_ov,))[
                "snapshot_json"
            ]
        )
        assert snap["effective_routes"]["coder"] == "alt-coder"
        assert snap["effective_routes"]["remediator"] == "alt-remediator"

        # selected_route returns None when a pinned route disappears on reload.
        assert selected_route(cfg, "coder", {"coder": "deleted-route"}) is None

        # Contributors cannot inspect review bundles or status for operator-started roots.
        op_wid = ctrl.intake_issues(
            [
                {
                    "repo": cfg.repositories[0],
                    "number": 99,
                    "title": "Operator owned",
                    "body": "",
                    "is_root": True,
                }
            ]
        )[0]
        with pytest.raises(ControllerError, match="did not start through work-start"):
            ctrl.work_review_bundle(op_wid, actor)
        with pytest.raises(ControllerError, match="did not start through work-start"):
            ctrl.work_status(op_wid, actor)

        # Remediators must be coder routes (not reviewer routes).
        base_coder = cfg.routes[cfg.role_routes["coder"]]
        cfg.routes["live-reviewer"] = replace(
            base_coder,
            id="live-reviewer",
            role="reviewer",
            harness="codex",
            evidence_kind="live",
            account_kind="subscription",
            auth_env="TEST_CODEX_AUTH",
        )
        wid_rev = ctrl.work_start(
            cfg.repositories[0], 24, actor, "Reviewer rem", "", execution_mode="factory"
        )["work_item_id"]
        with pytest.raises(ControllerError, match="must be a coder route"):
            ctrl.work_plan(
                wid_rev,
                actor,
                a_plan(),
                route_overrides={"remediator": "live-reviewer"},
            )
        assert "live-reviewer" not in {
            r["route_id"] for r in ctrl.work_routes(actor)["roles"]["remediator"]
        }

        # Distinct reviewer model covers remediator too (including defaults).
        cfg.routes["live-coder"] = replace(
            base_coder,
            id="live-coder",
            role="coder",
            harness="codex",
            model="gpt-5-codex",
            evidence_kind="live",
            account_kind="subscription",
            auth_env="TEST_CODEX_AUTH",
        )
        cfg.routes["live-remediator-same"] = replace(
            base_coder,
            id="live-remediator-same",
            role="coder",
            harness="codex",
            model="gpt-5-review",
            evidence_kind="live",
            account_kind="subscription",
            auth_env="TEST_CODEX_AUTH",
        )
        cfg.routes["live-reviewer-distinct"] = replace(
            base_coder,
            id="live-reviewer-distinct",
            role="reviewer",
            harness="codex",
            model="gpt-5-review",
            evidence_kind="live",
            account_kind="subscription",
            auth_env="TEST_CODEX_AUTH",
        )
        cfg.raw["operators"] = {
            **cfg.raw.get("operators", {}),
            "require_distinct_reviewer_model": True,
        }
        with pytest.raises(ControllerError, match="distinct model from remediator"):
            ctrl.work_plan(
                wid_rev,
                actor,
                a_plan(),
                route_overrides={
                    "coder": "live-coder",
                    "remediator": "live-remediator-same",
                    "reviewer": "live-reviewer-distinct",
                },
            )

        # diff_path is never leaked and diff_truncated marks oversized diffs.
        bundle = ctrl.work_review_bundle(wid, actor)
        assert "diff_path" not in bundle
        assert bundle["diff_truncated"] is False
        cand = json.loads(
            store.one("SELECT candidate_commits FROM work_items WHERE id=?", (wid,))[
                "candidate_commits"
            ]
        )[cfg.repositories[0]]
        patch_file = store.resolve_path(cand["archive"]) / "diff.patch"
        patch_file.write_text("x" * 70000)
        truncated_bundle = ctrl.work_review_bundle(wid, actor)
        assert truncated_bundle["diff_truncated"] is True
        assert len(truncated_bundle["diff"]) == 65536
    finally:
        store.close()


def test_phase1_config_validation_strict_remediation_rules(tmp_path):
    cfg = cfg_for(tmp_path / "state")
    raw_text = Path(cfg.source_path).read_text()
    # max_passes > 2 rejected (constitution limit is 2).
    with pytest.raises(ConfigError, match="max_passes must be <= 2"):
        parse_toml_bytes(
            (
                raw_text
                + '\n[remediation]\nenabled = true\nmax_passes = 3\nrequired_reviewers = ["cursor-bugbot"]\n'
            ).encode(),
            cfg.source_path,
        )
    # enabled = true without required_reviewers rejected.
    with pytest.raises(ConfigError, match="required_reviewers is required"):
        parse_toml_bytes(
            (raw_text + "\n[remediation]\nenabled = true\nmax_passes = 2\n").encode(),
            cfg.source_path,
        )
    # Invalid bot name rejected.
    with pytest.raises(ConfigError, match="invalid bot name"):
        parse_toml_bytes(
            (
                raw_text
                + '\n[remediation]\nenabled = true\nrequired_reviewers = ["bad bot!"]\n'
            ).encode(),
            cfg.source_path,
        )
    # Valid config with [prompts] remediator passes.
    rem_prompt = tmp_path / "remediator.md"
    rem_prompt.write_text("Custom remediator guidance.\n")
    valid = parse_toml_bytes(
        (
            raw_text
            + f'\nremediator = "{rem_prompt}"\n[remediation]\nenabled = true\nmax_passes = 2\nrequired_reviewers = ["cursor[bot]", "devin-ai-integration[bot]"]\n'
        ).encode(),
        cfg.source_path,
    )
    assert valid.remediation["max_passes"] == 2
    assert valid.prompts["remediator"] == str(rem_prompt)


@pytest.mark.parametrize("mode", ["change", "commit_change", "fenced"])
def test_phase2_remediation_change_commit_and_fenced_output_accepts(
    tmp_path, monkeypatch, mode
):
    from dark_factory.adapters.harness.fake import FakeHarness

    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "default_route": "alt-remediator",
        "required_reviewers": ["cursor-bugbot"],
    }
    monkeypatch.setattr(
        Worker,
        "_harness",
        lambda self, route: FakeHarness(remediator_mode=mode),
    )
    try:
        actor = "contributor:agy-main"
        wid, worker = _run_to_awaiting_review(cfg, store, ctrl, 30, actor=actor)
        sha_before = ctrl.work_status(wid, actor)["candidate"]

        ctrl.work_feedback(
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
        worker.run_loop()

        status = ctrl.work_status(wid, actor)
        assert status["status"] == "awaiting_review"
        sha_after = status["candidate"]
        assert sha_after != sha_before

        # Prior check and review jobs were marked superseded_by_remediation.
        statuses = {j["status"] for j in ctrl.jobs(wid)}
        assert "superseded_by_remediation" in statuses

        # Candidate can now be accepted cleanly (no stale evidence error).
        ctrl.record_manual_gate(
            wid, "Inspect candidate diff", sha_after, "human-tester", "verified"
        )
        ctrl.accept(wid, "human-tester")
        assert ctrl.work_status(wid, actor)["status"] == "accepted"
    finally:
        store.close()


@pytest.mark.parametrize(
    "mode", ["broken_check", "scope_violation", "malformed", "reviewer_reject"]
)
def test_phase2_failed_remediation_restores_prior_candidate_and_accepts(
    tmp_path, monkeypatch, mode
):
    from dark_factory.adapters.harness.fake import FakeHarness

    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 1,
        "default_route": "alt-remediator",
        "required_reviewers": ["cursor-bugbot"],
    }
    review_calls = {"n": 0}

    def scripted_reviewer(prompt, workspace, extra):
        review_calls["n"] += 1
        if mode == "reviewer_reject" and review_calls["n"] >= 2:
            return json.dumps(
                {
                    "passed": False,
                    "findings": [
                        {
                            "severity": "blocking",
                            "rule_id": "R1",
                            "file": "message.py",
                            "line": 1,
                            "message": "Regression found in remediation",
                            "evidence": "check:fixture-check",
                        }
                    ],
                    "summary": "Remediation review rejected",
                    "criteria": [
                        {
                            "id": c["id"],
                            "status": "failed",
                            "evidence": ["check:" + name for name in c["checks"]],
                        }
                        for c in extra.get("criteria", [])
                    ],
                }
            )
        return None

    rem_mode = "change" if mode == "reviewer_reject" else mode
    monkeypatch.setattr(
        Worker,
        "_harness",
        lambda self, route: FakeHarness(
            scripted={"reviewer": scripted_reviewer}
            if mode == "reviewer_reject"
            else None,
            remediator_mode=rem_mode,
        ),
    )
    try:
        actor = "contributor:agy-main"
        wid, worker = _run_to_awaiting_review(cfg, store, ctrl, 31, actor=actor)
        sha_before = ctrl.work_status(wid, actor)["candidate"]

        ctrl.work_feedback(
            wid,
            actor,
            [
                {
                    "thread_id": "t-fail",
                    "path": "message.py",
                    "line": 1,
                    "body": "Fix it",
                }
            ],
        )
        worker.run_loop()

        # Restored to awaiting_review with prior candidate and failure flagged.
        status = ctrl.work_status(wid, actor)
        assert status["status"] == "awaiting_review"
        assert status["candidate"] == sha_before

        bundle = ctrl.work_review_bundle(wid, actor)
        assert bundle["remediation_failed"] is True
        assert bundle["remediation_log"][0]["status"] == "failed"
        assert bundle["remediation_log"][0]["failure"]

        packet = ctrl.review_packet(wid)
        assert packet["exec_summary"]["remediation_failed"] is True

        # Failed pass still counts toward max_passes = 1.
        with pytest.raises(ControllerError, match="remediation pass limit"):
            ctrl.work_feedback(wid, actor, ["Second try"])

        # Earlier candidate remains cleanly acceptable!
        ctrl.record_manual_gate(
            wid, "Inspect candidate diff", sha_before, "human-tester", "verified prior"
        )
        ctrl.accept(wid, "human-tester")
        assert ctrl.work_status(wid, actor)["status"] == "accepted"
    finally:
        store.close()


def test_phase2_remediation_timeout_resumes_or_stops_and_cancel_cancels(
    tmp_path, monkeypatch
):
    from dark_factory.adapters.harness.fake import FakeHarness

    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "default_route": "alt-remediator",
        "required_reviewers": ["cursor-bugbot"],
    }
    state = {"mode": "timeout"}
    monkeypatch.setattr(
        Worker,
        "_harness",
        lambda self, route: FakeHarness(remediator_mode=state["mode"]),
    )
    try:
        actor = "contributor:agy-main"
        wid, worker = _run_to_awaiting_review(cfg, store, ctrl, 32, actor=actor)
        sha_before = ctrl.work_status(wid, actor)["candidate"]

        ctrl.work_feedback(
            wid,
            actor,
            [
                {
                    "thread_id": "t-to",
                    "path": "message.py",
                    "line": 1,
                    "body": "Slow fix",
                }
            ],
        )
        worker.run_loop(1)
        ctrl.settle_interruptions()
        # Timeout is an interruption (waits for human decision, does not discard pass).
        assert ctrl.work_status(wid, actor)["status"] == "interrupted"

        # Operator stops the interrupted remediation -> restores prior acceptable candidate.
        ctrl.stop_work(wid, "human-tester", "timed out")
        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert ctrl.work_status(wid, actor)["candidate"] == sha_before

        # Second pass: operator cancels the remediation job -> root is cancelled.
        ctrl.work_feedback(
            wid,
            actor,
            [
                {
                    "thread_id": "t-cancel",
                    "path": "message.py",
                    "line": 1,
                    "body": "Cancel me",
                }
            ],
        )
        claimed = ctrl.claim_job("w", ["native", "fake", "environment:local"])
        assert claimed is not None
        ctrl.cancel_job(claimed["job"]["id"], "human-tester")
        ctrl.finish_attempt(
            claimed["attempt_id"],
            False,
            "",
            0,
            None,
            error="cancelled",
            cancelled=True,
        )
        assert ctrl.work_status(wid, actor)["status"] == "cancelled"
    finally:
        store.close()


def test_phase2_budget_reservation_and_write_access_across_adapters(
    tmp_path, monkeypatch
):
    from dark_factory.adapters.harness.codex import CodexHarness
    from dark_factory.adapters.harness.pi import PiHarness
    from dark_factory.execution.roles import is_write_role

    assert is_write_role("coder") is True
    assert is_write_role("remediator") is True
    assert is_write_role("reviewer") is False
    assert is_write_role(None) is False

    # Verify PiHarness grants write tools to remediator and read-only to reviewer.
    pi_argvs = {}

    def fake_supervise(self, argv, *args, **kwargs):
        pi_argvs[len(pi_argvs)] = argv
        return 1, b"", b"stop"

    from dark_factory.runner import CommandRunner

    monkeypatch.setattr(CommandRunner, "supervise", fake_supervise)
    for idx, role in enumerate(("remediator", "reviewer")):
        rt = tmp_path / f"pi-rt-{idx}"
        rt.mkdir()
        h = PiHarness("pi")
        list(
            h.start(
                "prompt",
                tmp_path,
                {
                    "role": role,
                    "runtime": rt,
                    "env": {"TEST_KEY": "k"},
                    "prefix": ["sandbox"],
                    "budget_cents": 10,
                    "timeout_seconds": 10,
                    "max_output_bytes": 10000,
                    "route": {
                        "provider": "p",
                        "model": "m",
                        "endpoint": "https://example.test",
                        "auth_env": "TEST_KEY",
                        "evidence_kind": "simulation",
                    },
                },
            )
        )
    assert "read,write,edit,grep,find,ls" in pi_argvs[0]
    assert "read,grep,find,ls" in pi_argvs[1]

    # Verify CodexHarness grants writable workspace paths to remediator and not reviewer.
    codex_argvs = {}

    def fake_codex_supervise(self, argv, *args, **kwargs):
        codex_argvs[len(codex_argvs)] = argv
        return 1, b"", b"stop"

    monkeypatch.setattr(CommandRunner, "supervise", fake_codex_supervise)
    auth_json = json.dumps(
        {
            "auth_mode": "chatgpt",
            "tokens": {
                "access_token": "a",
                "refresh_token": "r",
                "id_token": "i",
            },
        }
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "message.py").write_text("x = 1\n")
    for idx, role in enumerate(("remediator", "reviewer")):
        rt = tmp_path / f"codex-rt-{idx}"
        (rt / "tmp").mkdir(parents=True)
        h = CodexHarness("codex")
        list(
            h.start(
                "prompt",
                ws,
                {
                    "role": role,
                    "runtime": rt,
                    "env": {"TEST_CODEX": auth_json},
                    "prefix": ["sandbox"],
                    "writable": ["message.py"],
                    "protected": [],
                    "budget_cents": 10,
                    "timeout_seconds": 10,
                    "max_output_bytes": 10000,
                    "route": {
                        "provider": "chatgpt-subscription",
                        "endpoint": "https://chatgpt.com/backend-api",
                        "model": "gpt-5.3-codex",
                        "auth_env": "TEST_CODEX",
                        "evidence_kind": "simulation",
                    },
                },
            )
        )
    rem_fs = " ".join(codex_argvs[0])
    rev_fs = " ".join(codex_argvs[1])
    assert f'"{(ws / "message.py").resolve()}"="write"' in rem_fs
    assert f'"{(ws / "message.py").resolve()}"="write"' not in rev_fs
    monkeypatch.undo()

    # Budget reservation: refuses remediation when remaining allowance cannot fund both steps.
    cfg, store, ctrl = build(tmp_path / "budget")
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "required_reviewers": ["cursor-bugbot"],
    }
    try:
        actor = "contributor:agy-main"
        wid, _ = _run_to_awaiting_review(cfg, store, ctrl, 33, actor=actor)
        # Leave only 10 cents remaining while review takes up to 50 cents -> cannot fund both.
        root = store.one(
            "SELECT spending_ceiling_cents FROM work_items WHERE id=?", (wid,)
        )
        store.execute(
            "UPDATE work_items SET spent_cents=? WHERE id=?",
            (root["spending_ceiling_cents"] - 10, wid),
        )
        with pytest.raises(ControllerError, match="cannot fund remediation and review"):
            ctrl.work_feedback(wid, actor, ["Needs fix"])
    finally:
        store.close()


def test_phase3_and_4_wait_dedupe_reopen_needs_human_and_early_acceptance(
    tmp_path, monkeypatch
):
    from dark_factory.adapters.harness.fake import FakeHarness

    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "wait_timeout_seconds": 900,
        "poll_interval_seconds": 1,
        "default_route": "alt-remediator",
        "required_reviewers": ["cursor-bugbot", "devin-ai-integration"],
    }
    host = FakeCodeHost()
    real_run_json = ctrl.runner.run_json

    def route_json(cmd, op, payload, req_id, timeout):
        if op in {"inspect_pr", "push_branch", "create_pr"}:
            return host.handle(
                {
                    "contract_version": 1,
                    "request_id": req_id,
                    "operation": op,
                    "input": payload,
                }
            )
        return real_run_json(cmd, op, payload, req_id, timeout)

    monkeypatch.setattr(ctrl.runner, "run_json", route_json)
    try:
        actor = "contributor:agy-main"
        wid, worker = _run_to_awaiting_review(cfg, store, ctrl, 40, actor=actor)
        sha1 = ctrl.work_status(wid, actor)["candidate"]

        # Register PR on FakeCodeHost at sha1.
        repo = cfg.repositories[0]
        branch = f"dark-factory/work/{wid.removeprefix('wi_')}-1"
        host.handle(
            {
                "contract_version": 1,
                "request_id": "p1",
                "operation": "push_branch",
                "input": {"repo": repo, "branch": branch, "head_sha": sha1},
            }
        )
        pr_ev = host.handle(
            {
                "contract_version": 1,
                "request_id": "p2",
                "operation": "create_pr",
                "input": {
                    "repo": repo,
                    "head": branch,
                    "base": "main",
                    "head_sha": sha1,
                    "title": "Test PR",
                },
            }
        )["evidence"]
        store.execute(
            "INSERT INTO pending_actions(id,kind,idempotency_key,payload_json,status,created_at) VALUES (?,?,?,?,?,?)",
            (
                "pa_pr",
                "create_pr",
                f"create_pr:{wid}",
                json.dumps(
                    {
                        "root": wid,
                        "input": {"repo": repo},
                        "result": {"evidence": pr_ev},
                    }
                ),
                "succeeded",
                "2026-12-01T00:00:00+00:00",
            ),
        )

        # Reviewer 1 reports a finding + resolved thread; reviewer 2 has NOT reported yet.
        host.prs[repo][0]["review_threads"] = [
            {
                "thread_id": "th-open-1",
                "resolved": False,
                "outdated": False,
                "path": "message.py",
                "line": 1,
                "comments": [
                    {
                        "id": "c-1",
                        "author": {"login": "cursor-bugbot"},
                        "commit": {"oid": sha1},
                        "createdAt": "2026-12-01T00:01:00Z",
                        "body": "Add docstring",
                        "url": "",
                    },
                    {
                        "id": "c-reply",
                        "author": {"login": "human-tester"},
                        "commit": {"oid": sha1},
                        "createdAt": "2026-12-01T00:02:00Z",
                        "body": "Good point",
                        "url": "",
                    },
                ],
            },
            {
                "thread_id": "th-resolved",
                "resolved": True,
                "outdated": False,
                "path": "message.py",
                "line": 2,
                "comments": [
                    {
                        "id": "c-res",
                        "author": {"login": "cursor-bugbot"},
                        "commit": {"oid": sha1},
                        "createdAt": "2026-12-01T00:01:00Z",
                        "body": "Already resolved",
                        "url": "",
                    }
                ],
            },
        ]
        # Poll 1: waits because devin-ai-integration is still outstanding!
        assert ctrl.remediation_tick() == []
        status = ctrl.work_status(wid, actor)
        assert status["review_phase"] == "pending"
        assert status["ready_for_review"] is False
        assert status["outstanding_reviewers"] == ["devin-ai-integration"]
        assert len(status["open_findings"]) == 1
        assert len(status["open_findings"][0]["context"]) == 1

        # Notifications hold while review_phase == pending.
        assert all(c["entity_id"] != wid for c in ctrl._notification_candidates())
        # work_wait holds while pending and returns after bounded timeout.
        waited = ctrl.work_wait(
            wid, actor, until_states=["ready_for_review"], timeout_seconds=0.05
        )
        assert waited["ready_for_review"] is False

        # Reviewer 2 arrives with a second finding -> ONE combined pass triggers!
        host.prs[repo][0]["review_threads"].append(
            {
                "thread_id": "th-open-2",
                "resolved": False,
                "outdated": False,
                "path": "message.py",
                "line": 2,
                "comments": [
                    {
                        "id": "c-2",
                        "author": {"login": "devin-ai-integration"},
                        "commit": {"oid": sha1},
                        "createdAt": "2026-12-01T00:03:00Z",
                        "body": "False positive nit",
                        "url": "",
                    }
                ],
            }
        )
        store.execute(
            "UPDATE external_reviews SET at='2020-01-01T00:00:00+00:00' WHERE root_id=?",
            (wid,),
        )
        triggered = ctrl.remediation_tick()
        assert len(triggered) == 1
        worker.run_loop()

        # Pass 1 ran with FakeHarness (saw "false positive" -> declined both -> no_op at sha1).
        # Next tick: both threads are closed by dispositions -> NOT re-triggered!
        store.execute(
            "UPDATE external_reviews SET at='2020-01-01T00:00:00+00:00' WHERE root_id=?",
            (wid,),
        )
        assert ctrl.remediation_tick() == []
        assert ctrl.work_status(wid, actor)["review_phase"] == "settled"
        assert ctrl.work_status(wid, actor)["ready_for_review"] is True
        assert ctrl.work_status(wid, actor)["open_findings"] == []

        # Non-reviewer reply does NOT reopen th-open-1.
        host.prs[repo][0]["review_threads"][0]["comments"].append(
            {
                "id": "c-human-2",
                "author": {"login": "human-tester"},
                "commit": {"oid": sha1},
                "createdAt": "2026-12-01T00:05:00Z",
                "body": "Following up",
                "url": "",
            }
        )
        store.execute(
            "UPDATE external_reviews SET at='2020-01-01T00:00:00+00:00' WHERE root_id=?",
            (wid,),
        )
        assert ctrl.remediation_tick() == []

        # New reviewer reply DOES reopen th-open-1! Script needs_human on pass 2.
        host.prs[repo][0]["review_threads"][0]["comments"].append(
            {
                "id": "c-rev-reopen",
                "author": {"login": "cursor-bugbot"},
                "commit": {"oid": sha1},
                "createdAt": "2026-12-01T00:06:00Z",
                "body": "Still missing docstring",
                "url": "",
            }
        )
        monkeypatch.setattr(
            Worker,
            "_harness",
            lambda self, route: FakeHarness(remediator_mode="needs_human"),
        )
        store.execute(
            "UPDATE external_reviews SET at='2020-01-01T00:00:00+00:00' WHERE root_id=?",
            (wid,),
        )
        triggered2 = ctrl.remediation_tick()
        assert len(triggered2) == 1
        worker.run_loop()

        # needs_human stays open for human operator, but does NOT re-trigger remediation!
        store.execute(
            "UPDATE external_reviews SET at='2020-01-01T00:00:00+00:00' WHERE root_id=?",
            (wid,),
        )
        assert ctrl.remediation_tick() == []
        after = ctrl.work_status(wid, actor)
        assert after["review_phase"] == "settled"
        assert len(after["open_findings"]) == 1
        assert after["open_findings"][0]["disposition"] == "needs_human"
    finally:
        store.close()


def test_phase4_early_acceptance_flag_audit_packet_external_gate_and_races(
    tmp_path, monkeypatch
):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw["remediation"] = {
        "enabled": True,
        "max_passes": 2,
        "wait_timeout_seconds": 900,
        "poll_interval_seconds": 1,
        "required_reviewers": ["cursor-bugbot"],
    }
    try:
        actor = "contributor:agy-main"
        wid, _ = _run_to_awaiting_review(cfg, store, ctrl, 41, actor=actor)
        sha = ctrl.work_status(wid, actor)["candidate"]

        # Record a PR evidence read where required reviewer has NOT reported -> review_phase == pending.
        store.execute(
            "INSERT INTO external_reviews(root_id,candidate,pr_number,url,actor,at,payload_json) VALUES (?,?,?,?,?,?,?)",
            (
                wid,
                sha,
                1,
                "https://fake.test/pr/1",
                "controller",
                "2026-12-01T00:00:00+00:00",
                json.dumps(
                    {
                        "head_sha": sha,
                        "url": "https://fake.test/pr/1",
                        "checks": [],
                        "statuses": [],
                        "reviews": [],
                        "review_threads": [],
                    }
                ),
            ),
        )
        assert ctrl.work_status(wid, actor)["review_phase"] == "pending"

        ctrl.record_manual_gate(
            wid, "Inspect candidate diff", sha, "human-tester", "ok"
        )
        # CLI without --allow-pending-reviews (allow_pending_reviews=False) refuses cleanly.
        with pytest.raises(
            ControllerError, match="outstanding reviewers: cursor-bugbot"
        ):
            ctrl.accept(wid, "human-tester", allow_pending_reviews=False)

        # Early accept with allow_pending_reviews=True succeeds and records context in audit + Packet 2.
        ctrl.accept(wid, "human-tester", allow_pending_reviews=True)
        assert ctrl.work_status(wid, actor)["status"] == "accepted"

        packet = ctrl.review_packet(wid)
        assert packet["acceptance"]["actor"] == "human-tester"
        assert packet["acceptance"]["candidate"] == sha
        assert packet["acceptance"]["review_phase"] == "pending"
        assert packet["acceptance"]["early"] is True
        assert packet["acceptance"]["outstanding_reviewers"] == ["cursor-bugbot"]

        audit_row = store.one(
            "SELECT payload_json FROM audit WHERE action='accept' ORDER BY rowid DESC LIMIT 1"
        )
        audit_payload = json.loads(audit_row["payload_json"])
        assert audit_payload["review_phase"] == "pending"
        assert audit_payload["outstanding_reviewers"] == ["cursor-bugbot"]

        # Race order 1: remediation cannot start after accept committed.
        with pytest.raises(ControllerError, match="awaiting review"):
            ctrl.trigger_remediation(wid, [{"thread_id": "t1", "body": "late"}])

        # Race order 2: once remediation pass starts, accept must wait for it to finish.
        wid2, _ = _run_to_awaiting_review(cfg, store, ctrl, 42, actor=actor)
        sha2 = ctrl.work_status(wid2, actor)["candidate"]
        ctrl.record_manual_gate(
            wid2, "Inspect candidate diff", sha2, "human-tester", "ok"
        )
        ctrl.trigger_remediation(wid2, [{"thread_id": "t2", "body": "fix"}])
        with pytest.raises(ControllerError, match="not awaiting review"):
            ctrl.accept(wid2, "human-tester", allow_pending_reviews=True)

        # Required external_acceptance gate STILL blocks early acceptance!
        from dark_factory.adapters.git.local import fixture

        cfg3, store3, ctrl3 = build(tmp_path / "ext_gate")
        try:
            cfg3.raw["remediation"] = {
                "enabled": True,
                "max_passes": 2,
                "required_reviewers": ["cursor-bugbot"],
            }
            cfg3.sources[cfg3.repositories[0]] = {
                **fixture(cfg3.state_dir),
                "external_acceptance": ["check:ci/build"],
            }
            wid3, _ = _run_to_awaiting_review(cfg3, store3, ctrl3, 43, actor=actor)
            sha3 = ctrl3.work_status(wid3, actor)["candidate"]
            ctrl3.record_manual_gate(
                wid3, "Inspect candidate diff", sha3, "human-tester", "ok"
            )
            with pytest.raises(ControllerError, match="outside review missing"):
                ctrl3.accept(wid3, "human-tester", allow_pending_reviews=True)
        finally:
            store3.close()
    finally:
        store.close()


def test_phase5_packet1_permitted_routes_and_mcp_schemas(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    _add_alt_routes(cfg)
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            50,
            actor,
            "Packet 1 routes",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        Worker(cfg, store, ctrl, "w").run_loop(2)

        packet = ctrl.review_packet(wid)
        assert "permitted_routes_by_role" in packet
        assert "alt-remediator" in packet["permitted_routes_by_role"]["remediator"]
        assert "remediation" in packet
        assert packet["remediation"]["enabled"] is False

        defs = {tool["name"]: tool for tool in definitions()}
        assert (
            defs["work_wait"]["inputSchema"]["properties"]["timeout_seconds"]["maximum"]
            == 20
        )
        assert defs["work_start"]["inputSchema"]["properties"]["execution_mode"][
            "enum"
        ] == [
            "external",
            "factory",
        ]
    finally:
        store.close()
