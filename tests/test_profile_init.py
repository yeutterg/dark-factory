"""Tests for init-profile strong defaults and the setup/Q&A skill."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

from test_external_work import a_plan, build

from dark_factory.cli import main
from dark_factory.config import (
    load_config,
    load_contributor_token,
    load_sibling_tokens,
)
from dark_factory.mcp import definitions
from dark_factory.pipeline import PIPELINE_PATH, init_repository
from dark_factory.preflight import inspect_configuration
from dark_factory.worker import Worker


def test_init_profile_defaults_to_remote_mirror_and_auto_tokens(
    tmp_path, capsys, monkeypatch
):
    out_toml = tmp_path / "profiles" / "factory.toml"
    state_dir = tmp_path / "state"
    for key in (
        "DF_OPERATOR_TOKEN",
        "DF_CONTRIBUTOR_TOKEN",
        "ACME_REMOTE_APP_WORKER_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    code = main(
        [
            "init-profile",
            "acme/remote-app",
            "--output",
            str(out_toml),
            "--state-dir",
            str(state_dir),
            "--backend",
            "rex",
            "--harness",
            "codex",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source_mode"] == "remote"
    assert payload["remote"] == "https://github.com/acme/remote-app.git"
    assert payload["checkout_path"] is None
    tokens_path = Path(payload["tokens_file"])
    assert tokens_path.is_file()
    assert stat.S_IMODE(tokens_path.stat().st_mode) == 0o600
    assert (
        "env"
        not in payload["mcp_server_config"]["mcpServers"]["dark-factory-remote-app"]
    )

    # MCP token loader must ONLY load contributor token — never operator or worker tokens.
    contrib_token = load_contributor_token(out_toml)
    assert len(contrib_token) >= 32
    assert "DF_OPERATOR_TOKEN" not in os.environ
    assert "ACME_REMOTE_APP_WORKER_TOKEN" not in os.environ

    # Operator loader loads all sibling tokens, and remote profile passes load_config + preflight source check.
    load_sibling_tokens(out_toml)
    assert len(os.environ["DF_OPERATOR_TOKEN"]) >= 32
    assert os.environ["DF_OPERATOR_TOKEN"] != contrib_token
    cfg = load_config(out_toml)
    pre = inspect_configuration(cfg)
    src_check = next(c for c in pre["checks"] if c["name"] == "source:acme/remote-app")
    assert src_check["passed"] is True
    assert src_check["details"]["mirror_present"] is False


def test_work_next_guides_caller_across_lifecycle(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    try:
        assert "work_next" in {t["name"] for t in definitions()}
        actor = "contributor:restful-orchestrator"

        # Cold call with no active work -> tells caller to call work_start.
        cold = ctrl.work_next(None, actor)
        assert cold["next_tool"] == "work_start"
        assert cold["who_acts"] == "mcp"
        assert cold["configured_repositories"] == list(cfg.repositories)

        # After work_start -> tells caller to call work_plan.
        started = ctrl.work_start(
            cfg.repositories[0],
            55,
            actor,
            "Make message ready",
            "",
            execution_mode="factory",
        )
        wid = started["work_item_id"]
        assert started["next_step"]["next_tool"] == "work_plan"
        assert ctrl.work_next(wid, actor)["next_tool"] == "work_plan"

        # After work_plan -> tells caller to wait while worker plans/critiques.
        planned = ctrl.work_plan(wid, actor, a_plan())
        assert planned["next_step"]["who_acts"] == "worker"
        assert planned["next_step"]["next_tool"] == "work_wait"

        # After planner + critic -> tells caller human approval is missing.
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        waiting = ctrl.work_next(wid, actor)
        assert waiting["who_acts"] == "human"
        assert "human plan approval" in waiting["missing"]

        # After approval + factory run -> ready for review bundle.
        ctrl.approve(wid, "human-tester")
        worker.run_loop()
        review = ctrl.work_next(wid, actor)
        assert review["ready_for_review"] is True
        assert review["next_tool"] == "work_review_bundle"

        # Cold call with active work item highlights it automatically.
        summary = ctrl.work_next(None, actor)
        assert summary["work_item_id"] == wid
        assert summary["next_tool"] == "work_review_bundle"
    finally:
        store.close()


def test_init_profile_generates_valid_config_with_strong_defaults(tmp_path, capsys):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=checkout, check=True)
    out_toml = tmp_path / "profiles" / "factory.toml"
    state_dir = tmp_path / "state"

    code = main(
        [
            "init-profile",
            "acme/demo-app",
            "--checkout",
            str(checkout),
            "--output",
            str(out_toml),
            "--state-dir",
            str(state_dir),
            "--backend",
            "rex",
            "--harness",
            "codex",
            "--port",
            "8751",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["backend"] == "rex"
    assert payload["rex_session"] == "Dark Factory"
    assert payload["harness"] == "codex"
    assert payload["api_port"] == 8751
    assert "dark-factory-demo-app" in payload["mcp_server_config"]["mcpServers"]

    # Generated TOML must pass strict schema validation.
    cfg = load_config(out_toml)
    assert cfg.repositories == ["acme/demo-app"]
    assert cfg.subprocess["backend"] == "rex"
    assert cfg.subprocess["scope"] == "attempts"
    assert cfg.subprocess["rex"]["session"] == "Dark Factory"
    assert cfg.subprocess["rex"]["autostart"] is True
    assert cfg.completion_review["enabled"] is True
    assert cfg.completion_review["max_plan_chars"] == 3000
    assert cfg.improvement["enabled"] is False
    assert cfg.improvement["repository"] == "acme/demo-app"
    assert cfg.remediation["enabled"] is False
    assert set(cfg.role_routes) == {"planner", "critic", "coder", "reviewer"}

    # Refuses accidental overwrite without --force.
    assert (
        main(
            [
                "init-profile",
                "acme/demo-app",
                "--checkout",
                str(checkout),
                "--output",
                str(out_toml),
            ]
        )
        != 0
    )
    assert "already exists" in capsys.readouterr().err


def test_init_repository_installs_setup_and_qa_skill(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True)
    written = init_repository(repo)
    assert written == [PIPELINE_PATH, "AGENTS.md"]
    skill_text = (repo / ".factory-skill" / "SKILL.md").read_text(encoding="utf-8")
    assert "Anti-Leakage Boundary" in skill_text
    assert "init-profile" in skill_text
    assert "most robust, strongest choice" in skill_text
