"""Regression tests for explicit state machines, TLC counterexamples, init-machine, and cleanup."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from test_external_work import a_plan, build

from dark_factory.adapters.harness.registry import capabilities
from dark_factory.cli import main
from dark_factory.config import load_config, load_sibling_tokens
from dark_factory.controller import ControllerError
from dark_factory.secrets import secret
from dark_factory.state_machines import (
    RELEASE_SM,
    WORK_ITEM_SM,
    InvalidTransitionError,
    ReleaseStatus,
    WorkStatus,
)
from dark_factory.worker import Worker


def test_declarative_state_machine_enforces_valid_transitions(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        actor = "contributor:test"
        wid = ctrl.work_start(
            cfg.repositories[0], 101, actor, "SM guard", "", execution_mode="factory"
        )["work_item_id"]
        assert WORK_ITEM_SM.can_transition(WorkStatus.SELECTED, WorkStatus.PLANNING)
        assert not WORK_ITEM_SM.can_transition(WorkStatus.SELECTED, WorkStatus.ACCEPTED)
        with pytest.raises(InvalidTransitionError):
            WORK_ITEM_SM.transition(store, wid, WorkStatus.ACCEPTED)
        WORK_ITEM_SM.transition(store, wid, WorkStatus.PLANNING)
        assert (
            store.one("SELECT status FROM work_items WHERE id=?", (wid,))["status"]
            == "planning"
        )
        assert not RELEASE_SM.can_transition(
            ReleaseStatus.CANCELLED, ReleaseStatus.RELEASED
        )
    finally:
        store.close()


def test_planning_stays_planning_and_blocks_pre_approval_checkout_and_submit(tmp_path):
    """Regression for TLC InvNoPreApprovalCheckout."""
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        actor = "contributor:ext"
        wid = ctrl.work_start(
            cfg.repositories[0], 102, actor, "Pre-approval guard", ""
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        claimed = ctrl.claim_job("w1", capabilities(cfg))
        assert claimed is not None
        assert (
            store.one("SELECT status FROM work_items WHERE id=?", (wid,))["status"]
            == "planning"
        )
        with pytest.raises(ControllerError, match="approves"):
            ctrl.work_checkout(wid, actor)
        with pytest.raises(ControllerError, match="approved"):
            ctrl.work_submit(wid, actor)
    finally:
        store.close()


def test_release_unstarted_claim_rolls_back_submission_intervention_and_instruction(
    tmp_path,
):
    """Regression for TLC InvSubmissionNotLost, InvNoOrphanedInstruction, InvInterventionNotLostOnUnstarted."""
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        actor = "contributor:ext"
        wid = ctrl.work_start(
            cfg.repositories[0], 103, actor, "Unstarted rollback", ""
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")

        checkout = ctrl.work_checkout(wid, actor)
        (Path(checkout["worktree"]) / "message.py").write_text(
            'def message():\n    return "ready"\n'
        )
        ctrl.work_submit(wid, actor)
        ctrl.intervene(wid, "Be thorough", "human-tester")

        impl_job = store.one(
            "SELECT id FROM jobs WHERE work_item_id=? AND kind='implement'", (wid,)
        )
        agent_task = store.one(
            "SELECT id FROM tasks WHERE root_id=? AND owner_kind='agent' LIMIT 1",
            (wid,),
        )
        store.execute(
            """INSERT INTO task_instructions
            (id,root_id,task_id,job_id,attempt_id,task_revision,payload_json,payload_digest,state,created_at)
            VALUES ('ins_1',?,?,?,NULL,1,'{}','d','queued','2026-01-01T00:00:00+00:00')""",
            (wid, agent_task["id"], impl_job["id"]),
        )

        claimed = ctrl.claim_job("w1", capabilities(cfg))
        assert claimed is not None
        att_id = claimed["attempt_id"]
        assert store.one("SELECT consumed FROM external_submissions")["consumed"] == 1
        assert (
            store.one("SELECT status FROM attempt_interventions")["status"]
            == "delivered"
        )
        assert (
            store.one("SELECT attempt_id FROM task_instructions WHERE id='ins_1'")[
                "attempt_id"
            ]
            == att_id
        )

        # Release the unstarted claim -> everything must roll back cleanly!
        assert ctrl.release_unstarted_claim(att_id, "w1", "worker restarted") is True
        assert store.one("SELECT consumed FROM external_submissions")["consumed"] == 0
        assert (
            store.one("SELECT status FROM attempt_interventions")["status"] == "pending"
        )
        assert (
            store.one("SELECT attempt_id FROM task_instructions WHERE id='ins_1'")[
                "attempt_id"
            ]
            is None
        )

        # Subsequent claim succeeds with the rolled-back submission and intervention!
        reclaimed = ctrl.claim_job("w1", capabilities(cfg))
        assert reclaimed is not None
        assert reclaimed["inputs"]["external"]["submission"]["seq"] == 1
        assert reclaimed["inputs"]["interventions"][0]["message"] == "Be thorough"
    finally:
        store.close()


def test_intervene_rejects_failed_root_and_cancel_syncs_packet(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        actor = "contributor:a"
        wid = ctrl.work_start(
            cfg.repositories[0],
            104,
            actor,
            "Cancel packet",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        claimed = ctrl.claim_job("w1", capabilities(cfg))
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
        row = store.one("SELECT status,packet_json FROM work_items WHERE id=?", (wid,))
        assert row["status"] == "cancelled"
        assert json.loads(row["packet_json"])["status"] == "cancelled"

        # Failed root rejects intervene.
        store.execute("UPDATE work_items SET status='failed' WHERE id=?", (wid,))
        with pytest.raises(ControllerError, match="terminal"):
            ctrl.intervene(wid, "Try again", "human-tester")
    finally:
        store.close()


def test_recover_releases_advances_passed_promoting_and_blocks_post_promote_cancel(
    tmp_path,
):
    """Regression for TLC InvNoStrandedPromotingRelease & InvCancelledReleaseStaysCancelled."""
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        rid = "rel_test_01"
        store.execute(
            """INSERT INTO releases
            (id,repo,kind,branch,commit_sha,pipeline_json,package_digest,status,reason,created_by,created_at)
            VALUES (?,?, 'beta', 'main', 'abc123', '{}', 'pkg1', 'promoting', '', 'human', '2026-01-01T00:00:00+00:00')""",
            (rid, cfg.repositories[0]),
        )
        store.execute(
            """INSERT INTO release_stages
            (release_id,stage,status,started_at,ended_at)
            VALUES (?,'promote','passed','2026-01-01T00:00:00+00:00','2026-01-01T00:01:00+00:00')""",
            (rid,),
        )
        # Cancel must be refused once promote stage already passed.
        with pytest.raises(ControllerError, match="promote stage already succeeded"):
            ctrl.release_cancel(rid, "human-tester")

        # Recovery must advance promoting + passed -> promoted (never stranded!).
        ctrl.recover_releases()
        assert (
            store.one("SELECT status FROM releases WHERE id=?", (rid,))["status"]
            == "promoted"
        )
    finally:
        store.close()


def test_init_machine_inherits_host_logins_with_sandboxed_overrides_and_mixed_roles(
    tmp_path, capsys, monkeypatch
):
    fake_home = tmp_path / "home"
    (fake_home / ".codex").mkdir(parents=True)
    (fake_home / ".codex" / "auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": "tok-a",
                    "refresh_token": "tok-r",
                    "id_token": "tok-i",
                },
            }
        )
    )
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-from-host"}})
    )
    machine_toml = tmp_path / "machine.toml"
    from dark_factory.profile_init import init_machine

    res = init_machine(
        output_path=machine_toml,
        backend="rex",
        rex_session="Dark Factory",
        sandboxed_tools=["pi"],
        home=fake_home,
    )
    assert res["logins"]["codex"]["mode"] == "inherit"
    assert res["logins"]["claude-code"]["mode"] == "inherit"
    assert res["logins"]["pi"]["mode"] == "sandboxed"

    out_toml = tmp_path / "repo-profile" / "factory.toml"
    state_dir = tmp_path / "state"
    for k in (
        "DF_OPERATOR_TOKEN",
        "DF_CONTRIBUTOR_TOKEN",
        "ACME_MIXED_WORKER_TOKEN",
        "ACME_MIXED_CODEX_AUTH_JSON",
        "ACME_MIXED_CODEX_AUTH_JSON_FILE",
        "ACME_MIXED_CLAUDE_OAUTH_TOKEN",
        "ACME_MIXED_CLAUDE_OAUTH_TOKEN_FILE",
        "ACME_MIXED_CLAUDE_OAUTH_TOKEN_JSON_PATH",
    ):
        monkeypatch.delenv(k, raising=False)

    code = main(
        [
            "init-profile",
            "acme/mixed",
            "--machine",
            str(machine_toml),
            "--output",
            str(out_toml),
            "--state-dir",
            str(state_dir),
            "--coder-harness",
            "codex",
            "--coder-model",
            "gpt-5.6-sol",
            "--planner-harness",
            "claude-code",
            "--critic-harness",
            "claude-code",
            "--reviewer-harness",
            "claude-code",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["role_harnesses"]["coder"] == "codex"
    assert payload["role_harnesses"]["reviewer"] == "claude-code"

    load_sibling_tokens(out_toml)
    cfg = load_config(out_toml)
    assert cfg.routes["codex-coder"].model == "gpt-5.6-sol"
    assert cfg.routes["claude-code-reviewer"].harness == "claude-code"
    # Verify inherited host login pointers resolve live via secrets.secret()!
    assert "tok-a" in secret("ACME_MIXED_CODEX_AUTH_JSON")
    assert secret("ACME_MIXED_CLAUDE_OAUTH_TOKEN") == "sk-ant-oat01-from-host"


def test_cleanup_gaps_tar_gz_and_abandoned_releases_swept(tmp_path):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("operators", {})["humans"] = ["human-tester"]
    try:
        # 1. Old *.tar.gz in external-recovery must be pruned.
        rec = cfg.state_dir / "external-recovery"
        rec.mkdir(parents=True)
        old_tar = rec / "wi_old-submitted-1.tar.gz"
        old_tar.write_bytes(b"old-tar")
        old_mtime = time.time() - (cfg.disk["keep_finished_days"] + 2) * 86400
        os.utime(old_tar, (old_mtime, old_mtime))

        # 2. Abandoned release build dir for a failed release must be swept.
        rel_dir = cfg.state_dir / "releases" / "rel_dead"
        rel_dir.mkdir(parents=True)
        (rel_dir / "build.tmp").write_text("junk")
        store.execute(
            """INSERT INTO releases
            (id,repo,kind,branch,commit_sha,pipeline_json,package_digest,status,reason,created_by,created_at)
            VALUES ('rel_dead',?, 'beta', 'main', 'abc', '{}', NULL, 'failed', 'err', 'h', '2026-01-01T00:00:00+00:00')""",
            (cfg.repositories[0],),
        )

        swept = ctrl.sweep_resources()
        assert not old_tar.exists()
        assert not rel_dir.exists()
        assert swept["by_area"].get("releases", 0) > 0
        assert swept["by_area"].get("external", 0) > 0
    finally:
        store.close()


def test_init_machine_detects_installed_tools_and_login_status(tmp_path):
    from dark_factory.profile_init import (
        _check_claude_creds_file,
        _check_codex_auth_file,
        init_machine,
    )

    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    codex_file = home / ".codex" / "auth.json"
    codex_file.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {"access_token": "a", "refresh_token": "b", "id_token": "c"},
            }
        )
    )
    ok, _ = _check_codex_auth_file(codex_file)
    assert ok is True

    (home / ".claude").mkdir(parents=True)
    claude_file = home / ".claude" / ".credentials.json"
    claude_file.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-valid"}})
    )
    ok_c, _ = _check_claude_creds_file(claude_file)
    assert ok_c is True

    # Expired Claude OAuth token is detected as not logged in.
    claude_file.write_text(
        json.dumps(
            {"claudeAiOauth": {"accessToken": "sk-ant-oat01-old", "expiresAt": 1000}}
        )
    )
    ok_exp, detail_exp = _check_claude_creds_file(claude_file)
    assert ok_exp is False
    assert "expired" in detail_exp

    res = init_machine(output_path=tmp_path / "machine.toml", home=home, force=True)
    assert "detected_tools" in res
    assert "runtime_tools" in res
    assert res["detected_tools"]["codex"]["logged_in"] is True
    assert res["detected_tools"]["claude-code"]["logged_in"] is False
