"""Regression tests for real-world multi-repo Dark Factory learnings."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from test_distributed import deployment
from test_loop import cfg_for

from dark_factory import artifacts, cli
from dark_factory.adapters.git import local
from dark_factory.config import load_config
from dark_factory.control.base import ControllerError
from dark_factory.controller import Controller
from dark_factory.execution import packages
from dark_factory.execution.service import ExecutionService
from dark_factory.profile_init import init_profile
from dark_factory.resume_policy import categorize
from dark_factory.store import Store
from dark_factory.worker import capabilities


def test_local_clone_uses_shallow_single_commit_and_pushes_to_remote(tmp_path):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    local.git(origin, "init", "--bare", "--quiet")

    src = tmp_path / "source"
    src.mkdir()
    local.git(src, "init", "--quiet")
    # Commit 1: large historical file that is later removed
    (src / "old_blob.bin").write_bytes(b"X" * 200_000)
    local.git(src, "add", "old_blob.bin")
    local.git(src, "commit", "-m", "add old blob")
    # Commit 2: delete old file and add current source
    (src / "old_blob.bin").unlink()
    (src / "app.py").write_text("VALUE = 1\n")
    local.git(src, "add", "-A")
    local.git(src, "commit", "-m", "replace with app")
    base = local.pin(src, "HEAD")
    local.git(src, "remote", "add", "origin", str(origin))
    local.git(src, "push", "--quiet", "origin", f"{base}:refs/heads/main")

    dest = tmp_path / "input-repo"
    local.clone(src, dest, base)
    assert local.git(dest, "rev-parse", "HEAD") == base
    assert local.git(dest, "rev-list", "--count", "HEAD") == "1"

    # Candidate commit built on top of the shallow clone pushes cleanly to origin
    (dest / "app.py").write_text("VALUE = 2\n")
    local.git(dest, "add", "app.py")
    local.git(dest, "commit", "-m", "candidate")
    head = local.git(dest, "rev-parse", "HEAD")
    local.git(
        dest, "push", "--quiet", str(origin), f"{head}:refs/heads/dark-factory/t1"
    )
    assert local.git(origin, "rev-parse", "refs/heads/dark-factory/t1") == head


def test_packages_max_bytes_supports_large_repos():
    assert packages.MAX_BYTES >= 512 * 1024 * 1024


def test_pack_failure_commits_attempt_failure_instead_of_rolling_back(
    tmp_path, monkeypatch
):
    cfg = deployment(tmp_path, monkeypatch)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        svc = ExecutionService(ctrl)
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            801,
            "contributor",
            title="Oversized repo test",
            body="Ensure pack refusal is persisted",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")

        def refuse_pack(_claimed):
            raise ValueError("package exceeds size limit")

        monkeypatch.setattr(svc, "_assignment", refuse_pack)
        with pytest.raises(ControllerError, match="package refused at pack time"):
            svc.claim(
                "worker1",
                "req-pack-fail",
                capacity={"load": 0.2, "free_gb": 50.0, "slots": 1},
            )

        # Worker heartbeat, failed attempt, and root failure MUST be committed (not rolled back)
        worker_row = store.one("SELECT last_heartbeat FROM workers WHERE id='worker1'")
        assert worker_row is not None and worker_row["last_heartbeat"]
        attempt = store.one(
            "SELECT status, error FROM attempts ORDER BY rowid DESC LIMIT 1"
        )
        assert attempt is not None
        assert attempt["status"] == "failed"
        assert (
            "package refused at pack time: package exceeds size limit"
            in attempt["error"]
        )
        root = store.one("SELECT status FROM work_items WHERE id=?", (wid,))
        assert root["status"] == "failed"
    finally:
        store.close()


def test_blocking_planner_question_pauses_as_needs_attention_without_auto_retry(
    tmp_path,
):
    assert (
        categorize(
            "invalid role result: blocking question requires operator decision and replan",
            False,
        )
        == "needs_attention"
    )
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            802,
            "contributor",
            title="Needs operator input",
            body="Ask a genuine blocking question",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        claimed = ctrl.claim_job("w1", capabilities(cfg))
        assert claimed is not None and claimed["job"]["kind"] == "plan"
        aid = claimed["attempt_id"]
        question_item = {
            "question": "Should repo-check also run cargo test?",
            "recommendation": "Add a cargo-test check to factory.toml.",
            "consequence": "Rust code has no automated test gate otherwise.",
            "blocking": True,
        }
        plan_output = json.dumps(
            {
                "why": "Check blocking question handling",
                "what": "Ask operator about missing check",
                "assumptions": ["Single repo"],
                "needs_input": [question_item],
                "acceptance": [
                    {
                        "id": "AC-01",
                        "description": "Checks pass",
                        "checks": ["fixture-check"],
                        "manual_gates": [],
                    }
                ],
                "tasks": [
                    {
                        "description": "Implement feature",
                        "checks": ["fixture-check"],
                    }
                ],
                "test_instructions": ["Run fixture-check"],
            }
        )
        arch = cfg.state_dir / "archives" / aid
        arch.mkdir(parents=True, exist_ok=True)
        (arch / "result.json").write_text(
            json.dumps(
                {
                    "ok": True,
                    "output": plan_output,
                    "inputs": claimed["inputs"],
                }
            )
        )
        artifacts.seal(arch, {"attempt_id": aid, "job_id": claimed["job"]["id"]})
        ctrl.finish_attempt(aid, True, plan_output, 5, str(arch))

        # Settle interruptions -> MUST ask immediately (0 auto-resumes!)
        assert ctrl.settle_interruptions("execution-supervisor") == 1
        intr = store.one(
            "SELECT category, outcome, detail FROM interruptions WHERE root_id=?",
            (wid,),
        )
        assert intr is not None
        assert intr["category"] == "needs_attention"
        assert intr["outcome"] == "asked"
        assert "Should repo-check also run cargo test?" in intr["detail"]
        root = store.one(
            "SELECT status, packet_json FROM work_items WHERE id=?", (wid,)
        )
        assert root["status"] == "interrupted"
        packet = json.loads(root["packet_json"])
        assert packet["needs_input"] == [question_item]
    finally:
        store.close()


def test_init_profile_auto_assigns_ports_and_supports_named_checks(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_harness_binary",
        lambda name: f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_version",
        lambda _bin, fallback: fallback,
    )
    profiles = tmp_path / "profiles"
    p1 = profiles / "acme__one" / "factory.toml"
    p2 = profiles / "acme__two" / "factory.toml"

    r1 = init_profile(
        "acme/one",
        output_path=p1,
        state_dir=tmp_path / "state1",
        harness="codex",
        checks={
            "cargo-fmt": ["/usr/bin/bash", "-c", "cargo fmt --check"],
            "cargo-test": ["/usr/bin/bash", "-c", "cargo test --workspace"],
        },
    )
    assert r1["api_port"] == 8745
    raw1 = tomllib.loads(p1.read_text())
    assert raw1["sources"]["acme/one"]["checks"] == ["cargo-fmt", "cargo-test"]
    assert raw1["commands"]["cargo-fmt"]["argv"] == [
        "/usr/bin/bash",
        "-c",
        "cargo fmt --check",
    ]
    assert load_config(p1).sources["acme/one"]["checks"] == ["cargo-fmt", "cargo-test"]

    # Second sibling profile auto-picks 8746 when api_port is omitted
    r2 = init_profile(
        "acme/two",
        output_path=p2,
        state_dir=tmp_path / "state2",
        harness="codex",
    )
    assert r2["api_port"] == 8746

    # Re-running --force on p1 preserves its existing port 8745
    r1_again = init_profile(
        "acme/one",
        output_path=p1,
        state_dir=tmp_path / "state1",
        harness="codex",
        force=True,
    )
    assert r1_again["api_port"] == 8745

    # CLI parser accepts --check-cmd and repeatable --check NAME=CMD
    parser = cli.build_parser()
    parsed = parser.parse_args(
        [
            "init-profile",
            "acme/three",
            "--check-cmd",
            "npm test",
            "--check",
            "lint=npm run lint",
            "--check",
            "types=npm run typecheck",
        ]
    )
    assert parsed.port is None
    assert parsed.check_cmd == "npm test"
    assert parsed.check == ["lint=npm run lint", "types=npm run typecheck"]
