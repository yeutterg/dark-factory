"""Cleanup of contributor worktrees once their reviewed change is published."""

from __future__ import annotations

import json
from pathlib import Path

import test_external_work as ext

from dark_factory.worker import Worker

ACTOR = "contributor:cleanup-test"


def prepared_checkout(tmp_path):
    cfg, store, ctrl = ext.build(tmp_path)
    wid = ext.start(ctrl, cfg, ACTOR)
    ctrl.work_plan(wid, ACTOR)
    worker = Worker(cfg, store, ctrl, "w")
    worker.run_loop(2)
    ctrl.approve(wid, "human-tester")
    tree = Path(ctrl.work_checkout(wid, ACTOR)["worktree"])
    (tree / "message.py").write_text(ext.READY)
    return cfg, store, ctrl, worker, wid, tree


def pr_payload(store, wid):
    root = store.one("SELECT * FROM work_items WHERE id=?", (wid,))
    candidate = json.loads(root["candidate_commits"])[root["repo"]]["commit"]
    return {
        "repo": root["repo"],
        "head": "candidate",
        "base": "main",
        "head_sha": candidate,
        "title": "Candidate",
    }


def test_create_pr_cleans_worktree_and_consumed_submissions_and_audits(
    tmp_path, monkeypatch
):
    cfg, store, ctrl, worker, wid, tree = prepared_checkout(tmp_path)
    try:
        ctrl.work_submit(wid, ACTOR)
        worker.run_loop()
        submissions = cfg.state_dir / "external-submissions" / wid
        assert submissions.is_dir()
        monkeypatch.setattr(
            ctrl.runner,
            "run_json",
            lambda *_args, **_kwargs: {
                "ok": True,
                "evidence": {"observed": True, "number": 1},
            },
        )
        ctrl.external_action(wid, "create_pr", pr_payload(store, wid), "operator")
        assert not tree.exists() and not submissions.exists()
        assert (
            store.one("SELECT worktree FROM external_work WHERE root_id=?", (wid,))[
                "worktree"
            ]
            is None
        )
        audit = store.one(
            "SELECT payload_json FROM audit WHERE action='worktree.cleaned_on_pr'"
        )
        assert json.loads(audit["payload_json"])["bytes_freed"] > 0
    finally:
        store.close()


def test_cleanup_preserves_unsubmitted_edits_before_delete(tmp_path):
    cfg, store, ctrl, _worker, wid, tree = prepared_checkout(tmp_path)
    try:
        (tree / "notes.txt").write_text("unique cleanup notes")
        assert ctrl.cleanup_root_worktree(wid) > 0
        patches = list((cfg.state_dir / "external-recovery").glob(f"{wid}-*.patch"))
        assert len(patches) == 1
        assert "unique cleanup notes" in patches[0].read_text()
        assert not tree.exists()
    finally:
        store.close()


def test_cleanup_keeps_unconsumed_submissions(tmp_path):
    cfg, store, ctrl, _worker, wid, tree = prepared_checkout(tmp_path)
    try:
        ctrl.work_submit(wid, ACTOR)
        submissions = cfg.state_dir / "external-submissions" / wid
        ctrl.cleanup_root_worktree(wid)
        assert not tree.exists()
        assert submissions.is_dir()
    finally:
        store.close()


def test_sweep_external_worktrees_cleans_pr_opened_roots(tmp_path):
    for marker_kind in ("pending_action", "published_marker"):
        cfg, store, ctrl, _worker, wid, tree = prepared_checkout(tmp_path / marker_kind)
        try:
            store.execute(
                "UPDATE work_items SET status='awaiting_review' WHERE id=?", (wid,)
            )
            if marker_kind == "pending_action":
                store.execute(
                    "INSERT INTO pending_actions"
                    "(id,kind,idempotency_key,payload_json,status,created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        "action-" + wid,
                        "create_pr",
                        "key-" + wid,
                        json.dumps({"root": wid}),
                        "succeeded",
                        "2026-01-01T00:00:00+00:00",
                    ),
                )
            else:
                store.set_op("work:published:" + wid, "published", "controller")
            assert ctrl.sweep_external_worktrees() > 0
            assert not tree.exists()
            assert (
                store.one("SELECT worktree FROM external_work WHERE root_id=?", (wid,))[
                    "worktree"
                ]
                is None
            )
        finally:
            store.close()
