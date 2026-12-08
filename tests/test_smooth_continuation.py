"""Tests for plain-language UX, answering planner questions, and polyglot init-profile."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from test_loop import cfg_for

from dark_factory import artifacts, cli, operator_commands
from dark_factory.config import load_config
from dark_factory.control.base import ControllerError
from dark_factory.controller import Controller
from dark_factory.profile_init import init_profile
from dark_factory.resume_policy import categorize
from dark_factory.store import Store
from dark_factory.ui import render as ui_render
from dark_factory.ui.app import DarkFactoryApp
from dark_factory.ui.projection import controller_projection
from dark_factory.ui.transport import LocalTransport
from dark_factory.worker import Worker, capabilities


def _pause_with_blocking_question(cfg, ctrl, wid, question_item):
    claimed = ctrl.claim_job("w1", capabilities(cfg))
    assert claimed is not None and claimed["job"]["kind"] == "plan"
    aid = claimed["attempt_id"]
    plan_output = json.dumps(
        {
            "why": "Keep settings safe during storage cleanup",
            "what": "Add retentionDays to the cleanup allow-list",
            "assumptions": ["Existing NVS key layout stays unchanged"],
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
                    "description": "Update allow-list and tests",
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
    assert ctrl.settle_interruptions("execution-supervisor") == 1
    return claimed


def test_planner_context_includes_configured_check_commands(tmp_path):
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            901,
            "contributor",
            title="Check brief commands",
            body="Ensure planner sees exact check argv",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        claimed = ctrl.claim_job("w1", capabilities(cfg))
        assert claimed is not None
        worker = Worker(cfg, store, ctrl, "w1")
        ws = tmp_path / "ws"
        ws.mkdir()
        brief_text = worker._context(claimed, ws)
        payload = json.loads(
            brief_text.split(
                "Factory factual brief (permissions are enforced by code):\n", 1
            )[1]
        )
        assert "check_commands" in payload
        assert "fixture-check" in payload["check_commands"]
        assert payload["check_commands"]["fixture-check"]["argv"][-1] == "verify.py"
    finally:
        store.close()


def test_answer_command_surfaces_plain_language_and_continues_planning(tmp_path):
    assert categorize("needs your answer: widen allowed paths?", False) == (
        "needs_attention"
    )
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            902,
            "contributor",
            title="Add retentionDays setting",
            body="Preserve retentionDays across storage cleanup",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")

        question = {
            "question": "Allow editing storage_reclaim_engine.cpp?",
            "recommendation": "Yes, add that single file to allowed paths.",
            "consequence": "Otherwise storage cleanup can erase retentionDays.",
            "blocking": True,
        }
        _pause_with_blocking_question(cfg, ctrl, wid, question)

        # Status & work_next surface the exact question and plain-English guidance
        st = ctrl.work_status(wid, "contributor")
        assert st["status"] == "interrupted"
        assert st["questions"] == [question]
        assert (
            "Allow editing storage_reclaim_engine.cpp?" in st["next_step"]["guidance"]
        )
        assert f"dark-factory answer {wid}" in st["next_step"]["guidance"]
        assert "blocking question requires operator decision" not in st["paused_reason"]

        nxt = ctrl.work_next(wid, "contributor")
        assert nxt["who_acts"] == "human"
        assert nxt["questions"] == [question]
        assert "Allow editing storage_reclaim_engine.cpp?" in nxt["guidance"]

        # Contributor / non-human cannot invoke answer (operator authority only)
        assert operator_commands.COMMANDS["answer"].contributor is False
        with pytest.raises(ControllerError, match="worker identities"):
            ctrl.answer(wid, "Yes", "contributor:mcp")

        # Human operator answers -> supersedes interruption and starts plan v2 with answer
        res = ctrl.answer(wid, "Yes, skip reclaim for now and document it.", "human-1")
        assert res["status"] == "planning"
        assert res["plan_version"] == 2
        assert "plan" in res["jobs"]

        intr = store.one("SELECT outcome FROM interruptions WHERE root_id=?", (wid,))
        assert intr["outcome"] == "superseded"

        root = store.one(
            "SELECT snapshot_json, plan_version FROM work_items WHERE id=?", (wid,)
        )
        assert root["plan_version"] == 2
        snap = json.loads(root["snapshot_json"])
        answers = [
            entry["answer"] for entry in snap["revision_feedback"] if "answer" in entry
        ]
        assert answers == ["Yes, skip reclaim for now and document it."]

        # CLI parser accepts `answer <wid> -m "..."`
        parsed = cli.build_parser().parse_args(["answer", wid, "-m", "Go ahead"])
        assert parsed.cmd == "answer"
        assert parsed.work_item_id == wid
        assert parsed.message == "Go ahead"
    finally:
        store.close()


def test_start_planning_directly_from_interrupted_without_stop_work(tmp_path):
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            903,
            "contributor",
            title="Replan from interrupted",
            body="Allow direct replan after editing factory.toml",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        _pause_with_blocking_question(
            cfg,
            ctrl,
            wid,
            {
                "question": "Add yarn test check?",
                "recommendation": "Add yarn test to factory.toml.",
                "consequence": "Tests would not run automatically.",
                "blocking": True,
            },
        )
        # Operator updates config and runs `plan` directly without needing `stop-work` first
        ctrl.start_planning(wid, "operator")
        row = store.one(
            "SELECT status, plan_version FROM work_items WHERE id=?", (wid,)
        )
        assert row["status"] == "planning"
        assert row["plan_version"] == 2
        intr = store.one("SELECT outcome FROM interruptions WHERE root_id=?", (wid,))
        assert intr["outcome"] == "superseded"
    finally:
        store.close()


def test_tui_displays_question_and_answers_with_y(tmp_path):
    cfg = cfg_for(tmp_path)
    store = Store(cfg.state_dir)
    try:
        ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            904,
            "contributor",
            title="TUI question flow",
            body="Answer question directly in TUI",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        ctrl.start_planning(wid, "operator")
        question = {
            "question": "Use 12-hour or 24-hour default?",
            "recommendation": "Use 24-hour default.",
            "consequence": "Changes initial slider value.",
            "blocking": True,
        }
        _pause_with_blocking_question(cfg, ctrl, wid, question)

        snap = controller_projection(ctrl, detail_id=wid)
        item = next(i for i in snap["items"] if i["id"] == wid)
        assert item["questions"] == [question]
        assert ui_render.where(item).plain == "needs your answer"
        assert ui_render.decision_keys(item)[0] == ("y", "answer & continue")
        assert any(
            "Use 12-hour or 24-hour default?" in line for line in item["summary"]
        )

        async def _drive():
            app = DarkFactoryApp(
                LocalTransport(ctrl), actor="human-1", initial_snapshot=snap
            )
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                await pilot.press("y")
                await pilot.pause()
                from textual.widgets import Input

                inp = app.screen.query_one("#prompt-input", Input)
                inp.value = "Use 24-hour default"
                await pilot.press("enter")
                await pilot.pause()

        asyncio.run(_drive())

        row = store.one(
            "SELECT status, plan_version FROM work_items WHERE id=?", (wid,)
        )
        assert row["status"] == "planning"
        assert row["plan_version"] == 2
    finally:
        store.close()


def test_init_profile_auto_detects_polyglot_checks_and_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_harness_binary",
        lambda name: f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_version",
        lambda _bin, fallback: fallback,
    )

    # 1. Node/TypeScript checkout with yarn.lock
    node_repo = tmp_path / "node-app"
    node_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=node_repo, check=True)
    for d in ("app", "components", "testing"):
        (node_repo / d).mkdir()
    (node_repo / "yarn.lock").write_text("")
    (node_repo / "package.json").write_text(
        json.dumps(
            {
                "name": "node-app",
                "scripts": {
                    "ts:check": "tsc --noEmit",
                    "lint": "eslint .",
                    "test": "jest --runInBand",
                },
            }
        )
    )
    node_toml = tmp_path / "profiles" / "node" / "factory.toml"
    node_meta = init_profile(
        "acme/node-app",
        checkout_path=node_repo,
        output_path=node_toml,
        state_dir=tmp_path / "state-node",
        harness="codex",
    )
    assert node_meta["checks"] == ["typecheck", "lint", "test"]
    assert node_meta["allowed_paths"] == ["app", "components", "testing"]
    node_cfg = load_config(node_toml)
    assert node_cfg.commands["typecheck"].command == [
        "/usr/bin/bash",
        "-c",
        "yarn ts:check",
    ]
    assert node_cfg.commands["lint"].command == ["/usr/bin/bash", "-c", "yarn lint"]
    assert node_cfg.commands["test"].command == ["/usr/bin/bash", "-c", "yarn test"]

    # 2. Rust checkout
    rust_repo = tmp_path / "rust-svc"
    rust_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=rust_repo, check=True)
    for d in ("crates", "tests"):
        (rust_repo / d).mkdir()
    (rust_repo / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n')
    rust_toml = tmp_path / "profiles" / "rust" / "factory.toml"
    rust_meta = init_profile(
        "acme/rust-svc",
        checkout_path=rust_repo,
        output_path=rust_toml,
        state_dir=tmp_path / "state-rust",
        harness="codex",
    )
    assert rust_meta["checks"] == ["cargo-fmt", "cargo-clippy", "cargo-test"]
    assert rust_meta["allowed_paths"] == ["tests", "crates"]
    assert load_config(rust_toml).sources["acme/rust-svc"]["checks"] == [
        "cargo-fmt",
        "cargo-clippy",
        "cargo-test",
    ]

    # 3. Embedded/C++ checkout with scripts/test/run_pre_commit_checks.sh
    fw_repo = tmp_path / "embedded-svc"
    fw_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=fw_repo, check=True)
    for d in ("components", "main", "scripts/test"):
        (fw_repo / d).mkdir(parents=True)
    (fw_repo / "scripts/test/run_pre_commit_checks.sh").write_text(
        "#!/bin/bash\nexit 0\n"
    )
    fw_toml = tmp_path / "profiles" / "fw" / "factory.toml"
    fw_meta = init_profile(
        "acme/embedded-svc",
        checkout_path=fw_repo,
        output_path=fw_toml,
        state_dir=tmp_path / "state-fw",
        harness="codex",
    )
    assert fw_meta["checks"] == ["pre-commit"]
    assert fw_meta["allowed_paths"] == ["components", "scripts", "main"]
    assert load_config(fw_toml).commands["pre-commit"].command == [
        "/usr/bin/bash",
        "scripts/test/run_pre_commit_checks.sh",
    ]


def test_bwrap_toolchain_ro_binds_and_env_isolation(tmp_path):
    from dark_factory.adapters.env.linux_bwrap import (
        sandbox_command,
        sandbox_environment,
    )

    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    cargo_home = tmp_path / "toolchains" / ".cargo"
    rustup_home = tmp_path / "toolchains" / ".rustup"
    node_bin = tmp_path / "toolchains" / "node" / "bin"
    for d in (workspace / "src", runtime, cargo_home / "bin", rustup_home, node_bin):
        d.mkdir(parents=True)

    pol = {
        "workspace": str(workspace),
        "runtime": str(runtime),
        "network": False,
        "writable": ["src"],
        "protected": [],
        "ro_binds": [str(cargo_home), str(rustup_home)],
        "extra_path": [str(cargo_home / "bin"), str(node_bin)],
        "toolchain_env": {
            "CARGO_HOME": str(cargo_home),
            "RUSTUP_HOME": str(rustup_home),
        },
    }
    argv = sandbox_command(pol, ["/usr/bin/bash", "-c", "cargo --version"])
    triples = [argv[i : i + 3] for i in range(len(argv) - 2)]
    assert ["--ro-bind", str(cargo_home), str(cargo_home)] in triples
    assert ["--ro-bind", str(rustup_home), str(rustup_home)] in triples

    env = sandbox_environment(
        pol,
        {
            "PATH": "/usr/bin:/bin",
            "GH_TOKEN": "secret-gh-token",
        },
    )
    assert "GH_TOKEN" not in env
    assert env["CARGO_HOME"] == str(cargo_home)
    assert env["RUSTUP_HOME"] == str(rustup_home)
    assert env["CARGO_TARGET_DIR"] == str(runtime.resolve() / "cargo-target")
    assert env["PATH"].startswith(f"{cargo_home / 'bin'}:{node_bin}:/usr/bin")

    # Rejects sensitive dirs and disallowed env vars
    for bad in (
        str(Path.home() / ".ssh"),
        str(Path.home() / ".codex"),
        str(Path.home() / ".config" / "dark-factory"),
        str(Path.home().resolve()),
        "/",
    ):
        with pytest.raises(ValueError):
            sandbox_command({**pol, "ro_binds": [bad]}, ["/bin/true"])

    with pytest.raises(ValueError, match="disallowed toolchain_env"):
        sandbox_environment(
            {**pol, "toolchain_env": {"OPENAI_API_KEY": "sk-secret"}},
            {"PATH": "/usr/bin"},
        )


def test_init_profile_configures_bwrap_toolchains_and_node_modules(
    tmp_path, monkeypatch
):
    from dark_factory import profile_init

    fake_home = tmp_path / "home"
    (fake_home / ".cargo" / "bin").mkdir(parents=True)
    (fake_home / ".rustup").mkdir(parents=True)
    (fake_home / ".local" / "share" / "mise" / "shims").mkdir(parents=True)
    checkout = tmp_path / "repo"
    (checkout / "node_modules" / ".bin").mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=checkout, check=True)

    monkeypatch.setattr(
        profile_init, "_detect_harness_binary", lambda name: f"/usr/bin/{name}"
    )
    monkeypatch.setattr(
        profile_init, "_detect_version", lambda _bin, fallback: fallback
    )
    orig_detect = profile_init._detect_host_toolchains
    monkeypatch.setattr(
        profile_init,
        "_detect_host_toolchains",
        lambda checkout_path=None, home=None: orig_detect(
            checkout_path=checkout_path, home=fake_home
        ),
    )

    out_toml = tmp_path / "profiles" / "poly" / "factory.toml"
    init_profile(
        "acme/poly",
        checkout_path=checkout,
        output_path=out_toml,
        state_dir=tmp_path / "state-poly",
        harness="codex",
    )
    cfg = load_config(out_toml)
    env_cfg = cfg.environments["local-bwrap"]
    assert str(fake_home / ".cargo") in env_cfg["ro_binds"]
    assert str(fake_home / ".rustup") in env_cfg["ro_binds"]
    assert str((checkout / "node_modules").resolve()) in env_cfg["ro_binds"]
    assert env_cfg["toolchain_env"]["CARGO_HOME"] == str(fake_home / ".cargo")
    assert env_cfg["toolchain_env"]["NODE_PATH"] == str(
        (checkout / "node_modules").resolve()
    )
    assert str(fake_home / ".cargo" / "bin") in env_cfg["extra_path"]
