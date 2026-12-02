"""Tests for init-profile strong defaults and the setup/Q&A skill."""

from __future__ import annotations

import json
import subprocess

from dark_factory.cli import main
from dark_factory.config import load_config
from dark_factory.pipeline import PIPELINE_PATH, init_repository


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
