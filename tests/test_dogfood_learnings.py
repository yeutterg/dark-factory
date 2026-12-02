"""Focused regressions for workstation dogfood discoveries."""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path

import pytest

from dark_factory.adapters.env import linux_bwrap
from dark_factory.profile_init import _detect_harness_binary, init_profile


def _policy(tmp_path: Path) -> dict:
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    runtime.mkdir()
    return {
        "workspace": str(workspace),
        "runtime": str(runtime),
        "network": True,
        "writable": [],
        "protected": [],
        "immutable_runtime_files": [],
    }


def test_bwrap_accepts_empty_argument_but_not_empty_executable(tmp_path):
    policy = _policy(tmp_path)
    assert linux_bwrap.sandbox_command(policy, ["echo", ""])[-2:] == ["echo", ""]
    with pytest.raises(ValueError, match="executable"):
        linux_bwrap.sandbox_command(policy, ["", "arg"])


def test_bwrap_binds_external_venv_root(tmp_path):
    policy = _policy(tmp_path)
    venv = tmp_path / "tool-venv"
    binary = venv / "bin" / "tool"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    (venv / "pyvenv.cfg").write_text("")
    argv = linux_bwrap.sandbox_command(policy, [str(binary)])
    assert ["--ro-bind", str(venv), str(venv)] in [
        argv[index : index + 3] for index in range(len(argv) - 2)
    ]


def test_mise_managed_harness_resolves_real_binary(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    monkeypatch.setattr("shutil.which", lambda _name: "/opt/mise/shims/claude")
    result = type("Result", (), {"returncode": 0, "stdout": str(binary) + "\n"})()
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: result)
    assert _detect_harness_binary("claude-code") == str(binary.resolve())


def test_init_profile_writes_rich_factory_and_worker_profiles(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text("[project]\nname='demo'\n")
    output = tmp_path / "profile" / "factory.toml"
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_harness_binary", lambda _: "/usr/bin/codex"
    )
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_version", lambda *_: "codex-cli 1"
    )
    result = init_profile(
        "acme/demo",
        checkout_path=checkout,
        output_path=output,
        state_dir=tmp_path / "state",
        harness="codex",
    )
    factory = tomllib.loads(output.read_text())
    worker_path = Path(result["worker_profile_path"])
    worker = tomllib.loads(worker_path.read_text())
    assert factory["operators"]["humans"]
    assert factory["sources"]["acme/demo"]["require_live_evidence"] is True
    assert "pyproject.toml" in factory["sources"]["acme/demo"]["protected_paths"]
    assert factory["commands"]["tracking"]["argv"][:3] == [
        os.sys.executable,
        "-m",
        "dark_factory",
    ]
    assert worker["project_id"] == "acme-demo"
    assert worker["worker_id"] == "local-worker"
    assert worker["accounts"]
    assert factory["continuation"]["max_plan_revisions"] == 2
    assert factory["budgets"]["planning_cents"] >= 900
    assert factory["budgets"]["root_cents"] >= 2500


def test_init_profile_multi_vendor_frontier_and_cheap_defaults(tmp_path, monkeypatch):
    from dark_factory.config import load_config

    monkeypatch.setattr(
        "dark_factory.profile_init._detect_harness_binary",
        lambda name: f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_version",
        lambda _bin, fallback: fallback,
    )
    # 1. Claude Opus 5.5 + GPT-5.6-sol
    p1 = tmp_path / "p1" / "factory.toml"
    init_profile(
        "acme/demo",
        output_path=p1,
        state_dir=tmp_path / "s1",
        role_harnesses={
            "planner": "claude-code",
            "critic": "claude-code",
            "reviewer": "claude-code",
            "coder": "codex",
        },
    )
    raw1 = tomllib.loads(p1.read_text())
    assert raw1["routes"]["claude-code-planner"]["model"] == "claude-opus-5-5"
    assert raw1["routes"]["claude-code-critic"]["model"] == "claude-opus-5-5"
    assert raw1["routes"]["claude-code-reviewer"]["model"] == "claude-opus-5-5"
    assert raw1["routes"]["codex-coder"]["model"] == "gpt-5.6-sol"
    assert load_config(p1).max_plan_revisions == 2

    # 2. Gemini 4 Neon planner/critic/reviewer + Gemini 4 Hydrogen coder
    p2 = tmp_path / "p2" / "factory.toml"
    init_profile(
        "acme/demo",
        output_path=p2,
        state_dir=tmp_path / "s2",
        harness="agy",
    )
    raw2 = tomllib.loads(p2.read_text())
    assert raw2["routes"]["agy-planner"]["model"] == "gemini-4-neon"
    assert raw2["routes"]["agy-critic"]["model"] == "gemini-4-neon"
    assert raw2["routes"]["agy-reviewer"]["model"] == "gemini-4-neon"
    assert raw2["routes"]["agy-coder"]["model"] == "gemini-4-hydrogen"
    cfg2 = load_config(p2)
    assert cfg2.routes["agy-planner"].pricing["input"] > 0
    assert cfg2.routes["agy-coder"].pricing["cache_write"] == 0

    # 3. Pi + DeepSeek 4.1 Flash cheap coder
    p3 = tmp_path / "p3" / "factory.toml"
    init_profile(
        "acme/demo",
        output_path=p3,
        state_dir=tmp_path / "s3",
        harness="pi",
    )
    raw3 = tomllib.loads(p3.read_text())
    assert raw3["routes"]["pi-coder"]["model"] == "deepseek/deepseek-4.1-flash"
    assert raw3["routes"]["pi-coder"]["provider"] == "openrouter"
    assert load_config(p3).routes["pi-coder"].model == "deepseek/deepseek-4.1-flash"


def test_resume_policy_classifies_oauth_revocation_as_credentials():
    from dark_factory.resume_policy import categorize

    assert categorize("OAuth token revoked", False) == "credentials"
    assert (
        categorize("Failed to authenticate. API Error: 401 authentication_error", False)
        == "credentials"
    )
    assert categorize("invalid api key for provider", False) == "credentials"


def test_critique_blocking_findings_auto_revise_plan(tmp_path):
    import json

    from dark_factory import artifacts
    from dark_factory.config import parse_toml_bytes
    from dark_factory.controller import Controller
    from dark_factory.store import Store
    from dark_factory.worker import capabilities

    text = Path("examples/factory.toml").read_text(encoding="utf-8")
    text = text.replace('state_dir = "./state"', f'state_dir = "{tmp_path}"')
    text = text.replace("root_cents = 2000", "root_cents = 2000\nplanning_cents = 500")
    text += (
        "\n[continuation]\nmax_resumes = 1\nmax_repairs = 0\nmax_plan_revisions = 1\n"
    )
    cfg = parse_toml_bytes(text.encode(), Path("examples/factory.toml").resolve())
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            101,
            "contributor",
            title="Add helper",
            body="Add a small helper function",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")

        def finish_role(job_kind: str, output: str):
            claimed = ctrl.claim_job("w1", capabilities(cfg))
            assert claimed is not None and claimed["job"]["kind"] == job_kind
            aid = claimed["attempt_id"]
            arch = cfg.state_dir / "archives" / aid
            arch.mkdir(parents=True, exist_ok=True)
            (arch / "result.json").write_text(
                json.dumps(
                    {
                        "ok": True,
                        "output": output,
                        "inputs": claimed["inputs"],
                    }
                )
            )
            artifacts.seal(arch, {"attempt_id": aid, "job_id": claimed["job"]["id"]})
            ctrl.finish_attempt(aid, True, output, 5, str(arch))

        plan_json = json.dumps(
            {
                "why": "Add helper function",
                "what": "Add a small helper function in src/",
                "assumptions": ["No external dependencies"],
                "needs_input": [],
                "acceptance": [
                    {
                        "id": "AC-01",
                        "description": "Helper works and checks pass",
                        "checks": ["fixture-check"],
                        "manual_gates": [],
                    }
                ],
                "tasks": [
                    {
                        "description": "Implement helper and test",
                        "checks": ["fixture-check"],
                    }
                ],
                "test_instructions": ["Run fixture-check"],
            }
        )
        finish_role("plan", plan_json)
        critique_fail = json.dumps(
            {
                "passed": False,
                "findings": ["Missing edge-case test for empty input"],
                "summary": "Plan needs an edge-case acceptance criterion",
            }
        )
        finish_role("critique", critique_fail)

        # Auto-revised to plan_version 2 with revision_feedback populated
        row = store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        assert row["status"] == "planning"
        assert row["plan_version"] == 2
        snap = json.loads(row["snapshot_json"])
        assert any(
            "Missing edge-case test for empty input" in str(fb.get("findings", ""))
            for fb in snap["revision_feedback"]
        )
        audit = store.one(
            "SELECT * FROM audit WHERE action='plan.auto_revise' ORDER BY rowid DESC LIMIT 1"
        )
        assert audit is not None

        # Second critique block exceeds max_plan_revisions=1 and settles as failed
        finish_role("plan", plan_json)
        finish_role("critique", critique_fail)
        row2 = store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        assert row2["status"] == "failed"
        assert row2["plan_version"] == 2
    finally:
        store.close()


def test_local_work_start_works_on_live_profile_without_tracker(tmp_path):
    from test_loop import cfg_for

    from dark_factory.control.base import ControllerError
    from dark_factory.controller import Controller
    from dark_factory.store import Store

    cfg = cfg_for(tmp_path)
    # Mark routes live and point tracking at a command that would fail if invoked.
    for route in cfg.routes.values():
        route.evidence_kind = "live"
    cfg.commands["tracking"].command = ["/nonexistent/tracker"]
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        with pytest.raises(ControllerError, match="non-empty title and body"):
            ctrl.work_start("yeutterg/dark-factory", 500, "contributor", local=True)
        status = ctrl.work_start(
            "yeutterg/dark-factory",
            500,
            "contributor",
            title="Local hardening task",
            body="Tighten validation in foo.py",
            execution_mode="factory",
            local=True,
        )
        assert status["status"] == "selected"
        row = store.one(
            "SELECT external_id, origin FROM work_items WHERE id=?",
            (status["work_item_id"],),
        )
        assert row["external_id"] == "local:yeutterg/dark-factory:issue:500"
        assert row["origin"] == "local"
        # Calling again is idempotent for the same contributor
        again = ctrl.work_start(
            "yeutterg/dark-factory",
            500,
            "contributor",
            title="Local hardening task",
            body="Tighten validation in foo.py",
            execution_mode="factory",
            local=True,
        )
        assert again["work_item_id"] == status["work_item_id"]
    finally:
        store.close()


def test_work_status_surfaces_worker_capacity_throttling(tmp_path, monkeypatch):
    from dark_factory.config import parse_toml_bytes
    from dark_factory.controller import Controller
    from dark_factory.execution.service import ExecutionService
    from dark_factory.store import Store

    monkeypatch.setenv("TEST_WORKER_TOKEN", "worker-secret-token")
    text = Path("examples/factory.toml").read_text(encoding="utf-8")
    text = text.replace('state_dir = "./state"', f'state_dir = "{tmp_path}"')
    text += (
        '\n[workers.w1]\ntoken_env = "TEST_WORKER_TOKEN"\n'
        'environments = ["local"]\nmax_load = 0.8\nmin_free_gb = 2\n'
    )
    cfg = parse_toml_bytes(text.encode(), Path("examples/factory.toml").resolve())
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        svc = ExecutionService(ctrl)
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            701,
            "contributor",
            title="Test capacity alert",
            body="Check throttling visibility",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        # Worker polls while overloaded -> returns None but records telemetry
        assert (
            svc.claim(
                "w1",
                "req-overloaded",
                capacity={"load": 1.45, "free_gb": 50.0, "slots": 1},
            )
            is None
        )
        st = ctrl.work_status(wid, "contributor")
        assert st["dispatch_blocked"] == ["w1: load 1.45 exceeds max_load 0.80"]
        assert "load 1.45 exceeds max_load 0.80" in st["next_step"]["guidance"]
        nxt = ctrl.work_next(wid, "contributor")
        assert nxt["dispatch_blocked"] == ["w1: load 1.45 exceeds max_load 0.80"]
    finally:
        store.close()


def test_shim_main_exits_cleanly_on_consumed_spec_without_runpy_warning(tmp_path):
    import subprocess
    import sys

    missing = tmp_path / "spec.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "dark_factory.subprocess_backends._shim_main",
            str(missing),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "RuntimeWarning" not in proc.stderr
    assert "already consumed or cleaned up" in proc.stderr
