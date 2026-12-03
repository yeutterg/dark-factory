"""Tests for incremental commits, ELI5 commit summaries, handoff artifacts, and tiered init."""

from __future__ import annotations

import json
from pathlib import Path

from test_loop import cfg_for

from dark_factory import cli, mcp
from dark_factory.adapters.git import local
from dark_factory.config import load_config
from dark_factory.controller import Controller
from dark_factory.profile_init import init_profile
from dark_factory.store import Store
from dark_factory.ui.projection import controller_projection
from dark_factory.ui.screens import IssueScreen
from dark_factory.worker import Worker, capabilities


def _init_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    local.git(root, "init", "-b", "main", "--quiet")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("VALUE = 1\n")
    (root / "protected.txt").write_text("keep\n")
    local.git(root, "add", ".")
    local.git(root, "commit", "-m", "Initial commit")
    return local.pin(root, "HEAD")


def test_capture_preserves_incremental_commits_and_checks_intermediate_history(
    tmp_path,
):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)

    # Commit 1
    (repo / "src" / "app.py").write_text("VALUE = 2\n")
    local.git(repo, "add", "src/app.py")
    local.git(
        repo,
        "commit",
        "-m",
        local.format_commit_message(
            "Raise default value to 2",
            ["Changes VALUE from 1 to 2 so callers get the new default."],
        ),
    )

    # Commit 2
    (repo / "src" / "helper.py").write_text("def greet():\n    return 'hi'\n")
    local.git(repo, "add", "src/helper.py")
    local.git(
        repo,
        "commit",
        "-m",
        local.format_commit_message(
            "Add greet helper",
            ["Adds a tiny greet function used by callers."],
        ),
    )
    head_before = local.git(repo, "rev-parse", "HEAD")

    res = local.capture(repo, base, ["src"], ["protected.txt"])
    assert res["scope_violations"] == []
    # Preserved the exact 2-commit chain without appending a "Factory candidate" commit
    assert res["commit"] == head_before
    assert len(res["commits"]) == 2
    assert res["commits"][0]["subject"] == "Raise default value to 2"
    assert "- Changes VALUE from 1 to 2" in res["commits"][0]["body"]
    assert res["commits"][1]["subject"] == "Add greet helper"
    assert all("Factory candidate" not in c["subject"] for c in res["commits"])

    # Security check: an intermediate commit touching a protected file then reverting it
    # MUST still be caught as a scope violation.
    bad_repo = tmp_path / "bad_repo"
    bad_base = _init_git_repo(bad_repo)
    (bad_repo / "protected.txt").write_text("tampered\n")
    local.git(bad_repo, "add", "protected.txt")
    local.git(bad_repo, "commit", "-m", "Sneak protected edit")
    (bad_repo / "protected.txt").write_text("keep\n")
    (bad_repo / "src" / "app.py").write_text("VALUE = 3\n")
    local.git(bad_repo, "add", ".")
    local.git(bad_repo, "commit", "-m", "Revert protected edit")
    bad_res = local.capture(bad_repo, bad_base, ["src"], ["protected.txt"])
    assert "protected.txt" in bad_res["scope_violations"]


def test_capture_uses_descriptive_fallback_message_never_factory_candidate(tmp_path):
    repo = tmp_path / "repo"
    base = _init_git_repo(repo)
    (repo / "src" / "app.py").write_text("VALUE = 99\n")
    msg = local.format_commit_message(
        "Update app value to 99",
        ["Sets VALUE to 99 so the demo passes.", "Keeps all existing files intact."],
    )
    res = local.capture(repo, base, ["src"], ["protected.txt"], commit_message=msg)
    assert res["scope_violations"] == []
    assert len(res["commits"]) == 1
    assert res["commits"][0]["subject"] == "Update app value to 99"
    assert "- Sets VALUE to 99" in res["commits"][0]["body"]
    assert "Factory candidate" not in res["commits"][0]["subject"]


def test_clean_coder_brief_handoff_markdown_and_commit_stack_end_to_end(tmp_path):
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            950,
            "contributor",
            title="Make message return ready",
            body="Update message() to return ready and keep verify.py green.",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        worker = Worker(cfg, store, ctrl, "w1")
        assert worker.run_loop(2) == 2  # plan + critique -> awaiting_approval

        # Handoff Markdown export works via controller + MCP catalog + CLI
        assert "work_handoff" in {t["name"] for t in mcp.definitions()}
        handoff = ctrl.handoff(wid)
        md = handoff["markdown"]
        assert md.startswith("# Handoff: Make message return ready")
        assert "## Why" in md
        assert "## What to build" in md
        assert "## Acceptance criteria" in md
        assert "## Working style" in md
        assert "trusted, capable engineer" in md
        assert "plain-English bulleted executive summary" in md

        ctrl.approve(wid, "human-1")

        # Inspect implement brief: controller-only metadata must be stripped
        claimed = ctrl.claim_job("w1", capabilities(cfg))
        assert claimed is not None and claimed["job"]["kind"] == "implement"
        ws = tmp_path / "inspect-ws"
        ws.mkdir()
        brief_text = worker._context(claimed, ws)
        payload = json.loads(
            brief_text.split(
                "Factory factual brief (permissions are enforced by code):\n", 1
            )[1]
        )
        req = payload["approved_requirements"]
        assert "proposal" in req
        for noisy in (
            "permitted_routes",
            "permitted_routes_by_role",
            "repair_policy",
            "remediation",
            "decision",
            "spending_ceiling_cents",
        ):
            assert noisy not in req

        # Release the inspection claim and run the full build -> check -> review loop
        assert ctrl.release_unstarted_claim(claimed["attempt_id"], "w1", "inspection")
        assert worker.run_loop(5) >= 3

        packet = ctrl.review_packet(wid)
        commits = packet["exec_summary"]["commits"]
        assert len(commits) >= 1
        assert commits[0]["subject"] == "Make message return ready"
        assert "Factory candidate" not in commits[0]["subject"]

        # TUI Changes renderer includes the commit stack
        snap = controller_projection(ctrl, detail_id=wid)
        item = next(i for i in snap["items"] if i["id"] == wid)
        screen = IssueScreen(wid)
        rendered = screen._changes(item)
        from rich.console import Console

        console = Console(record=True, width=100)
        console.print(rendered)
        text = console.export_text()
        assert "1 commit(s)" in text
        assert "Make message return ready" in text
    finally:
        store.close()


def test_prompts_have_no_emdashes_and_include_craftsmanship_rules():
    prompts_dir = Path("src/dark_factory/agents/prompts")
    for name in ("planner.md", "critic.md", "coder.md", "remediator.md", "reviewer.md"):
        body = (prompts_dir / name).read_text(encoding="utf-8")
        assert "—" not in body, f"em-dash found in {name}"
    coder = (prompts_dir / "coder.md").read_text(encoding="utf-8")
    assert "Simplification pass" in coder
    assert "API and inline documentation pass" in coder
    assert "Incremental commits" in coder
    assert "explain it like I'm five" in coder
    assert Path("src/dark_factory/agents/skills/simplify-diff/SKILL.md").is_file()


def test_init_profile_includes_simplify_diff_and_supports_tiered_roles(
    tmp_path, monkeypatch
):
    from dark_factory import profile_init

    monkeypatch.setattr(
        profile_init, "_detect_harness_binary", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(
        profile_init, "_detect_version", lambda _bin, fallback: fallback
    )
    monkeypatch.setattr(
        profile_init.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"claude", "agy", "codex"} else None,
    )

    out_toml = tmp_path / "profiles" / "tiered" / "factory.toml"
    meta = init_profile(
        "acme/tiered-app",
        output_path=out_toml,
        state_dir=tmp_path / "state-tiered",
        tiered=True,
    )
    assert meta["role_harnesses"] == {
        "planner": "claude-code",
        "critic": "claude-code",
        "coder": "agy",
        "reviewer": "claude-code",
    }
    cfg = load_config(out_toml)
    assert any(skill.endswith("simplify-diff") for skill in cfg.skills)
    assert cfg.routes["claude-code-planner"].model == "claude-opus-5-5"
    assert cfg.routes["agy-coder"].model == "gemini-4-hydrogen"

    # CLI flags parse cleanly
    parser = cli.build_parser()
    p_init = parser.parse_args(["init-profile", "acme/demo", "--tiered"])
    assert p_init.tiered is True
    p_handoff = parser.parse_args(
        ["handoff", "wi_abc123", "--version", "2", "--output", "handoff.md"]
    )
    assert p_handoff.cmd == "handoff"
    assert p_handoff.version == 2
    assert p_handoff.output == Path("handoff.md")
