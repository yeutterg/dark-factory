from __future__ import annotations

import copy
import json
import stat
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_distributed import deployment, selected

from dark_factory.cli import _dispatch, build_parser
from dark_factory.config import ConfigError, validate_raw
from dark_factory.controller import Controller
from dark_factory.execution.policy import effective_soft_load
from dark_factory.execution.service import ExecutionService
from dark_factory.profile_init import init_worker
from dark_factory.store import Store

PROMPTS = Path("src/dark_factory/agents/prompts")


def _controller(tmp_path, monkeypatch):
    cfg = deployment(tmp_path, monkeypatch)
    store = Store(cfg.state_dir)
    return Controller(cfg, store, PROMPTS), store


def _factory_toml(path):
    path.write_text(
        """[project]
id = "project-one"
[routes.coder]
billing_account = "project-codex"
provider = "chatgpt-subscription"
account_kind = "subscription"
auth_env = "PROJECT_CODEX_AUTH"
"""
    )
    return path


def test_worker_soft_load_validation_and_default(tmp_path, monkeypatch):
    cfg = deployment(tmp_path, monkeypatch)
    assert effective_soft_load({"max_load": 0.8}) == 0.6
    for value in (0.1, 0.8):
        raw = copy.deepcopy(cfg.raw)
        raw["workers"]["worker1"].update(max_load=0.8, soft_load=value)
        validate_raw(raw, cfg.source_path, "test")
    for value in (0, -1, 0.9, "0.6"):
        raw = copy.deepcopy(cfg.raw)
        raw["workers"]["worker1"].update(max_load=0.8, soft_load=value)
        with pytest.raises(ConfigError):
            validate_raw(raw, cfg.source_path, "test")


def _planning_root(ctrl, number):
    wid = ctrl.intake_issues(
        [
            {
                "repo": ctrl.cfg.repositories[0],
                "number": number,
                "title": f"root {number}",
                "body": "work",
                "is_root": True,
            }
        ]
    )[0]
    ctrl.start_planning(wid)
    return wid


def test_closest_to_done_first_scheduling_prioritizes_review_and_check_over_plan(
    tmp_path, monkeypatch
):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        roots = [_planning_root(ctrl, number) for number in (101, 102, 103)]
        for wid, kind in zip(roots, ("plan", "implement", "review"), strict=True):
            store.execute("UPDATE jobs SET kind=? WHERE work_item_id=?", (kind, wid))
            if kind != "plan":
                store.execute(
                    "UPDATE work_items SET approved_digest='test' WHERE id=?", (wid,)
                )
        monkeypatch.setattr(ctrl, "_approval_current", lambda root: True)
        claim = ctrl.claim_job("worker1", ["native", "fake", "environment:local"])
        assert claim["job"]["kind"] == "review" and claim["work_item"]["id"] == roots[2]
    finally:
        store.close()


def test_closest_to_done_tiebreak_by_remaining_jobs_then_created_at(
    tmp_path, monkeypatch
):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        older, fewer = (_planning_root(ctrl, number) for number in (111, 112))
        store.execute(
            "UPDATE work_items SET approved_digest='test' WHERE id IN (?,?)",
            (older, fewer),
        )
        store.execute(
            "UPDATE jobs SET kind='review' WHERE work_item_id IN (?,?)", (older, fewer)
        )
        original = store.one("SELECT * FROM jobs WHERE work_item_id=?", (older,))
        store.execute(
            "INSERT INTO jobs(id,logical_id,work_item_id,kind,status,depends_on,spec_json,plan_version) VALUES (?,?,?,?,?,?,?,?)",
            (
                "extra-job",
                "extra",
                older,
                "check",
                "blocked",
                "[]",
                original["spec_json"],
                original["plan_version"],
            ),
        )
        monkeypatch.setattr(ctrl, "_approval_current", lambda root: True)
        claim = ctrl.claim_job("worker1", ["native", "fake", "environment:local"])
        assert claim["work_item"]["id"] == fewer
    finally:
        store.close()


def test_pressured_worker_finishes_in_flight_jobs_and_blocks_new_runs(
    tmp_path, monkeypatch
):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        selected(ctrl)
        assert (
            ExecutionService(ctrl).claim(
                "worker1", "pressured", {"load": 3.5, "free_gb": 10, "slots": 1}
            )
            is None
        )
        telemetry = json.loads(
            store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
        )
        assert telemetry["pressure"] == "finishing_only"
    finally:
        store.close()


def test_pressure_never_cancels_leased_attempts(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        selected(ctrl)
        service = ExecutionService(ctrl)
        assignment = service.claim("worker1", "lease")
        aid = assignment["claim"]["attempt_id"]
        service.claim("worker1", "overload", {"load": 5, "free_gb": 10, "slots": 1})
        assert (
            store.one("SELECT status FROM attempts WHERE id=?", (aid,))[0] == "leased"
        )
    finally:
        store.close()


def test_overloaded_and_healthy_pressure_states(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        service = ExecutionService(ctrl)
        service.claim("worker1", "disk", {"load": 0.1, "free_gb": 1, "slots": 1})
        assert (
            json.loads(
                store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
            )["pressure"]
            == "overloaded"
        )
        service.claim("worker1", "healthy", {"load": 0.1, "free_gb": 10, "slots": 1})
        assert (
            json.loads(
                store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
            )["pressure"]
            == "healthy"
        )
    finally:
        store.close()


def test_pressured_worker_sheds_to_healthier_peer_machine(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        service = ExecutionService(ctrl)
        service.claim("worker2", "online", {"load": 0.2, "free_gb": 10, "slots": 1})
        selected(ctrl)
        assert (
            service.claim("worker1", "shed", {"load": 3.5, "free_gb": 10, "slots": 1})
            is None
        )
        telemetry = json.loads(
            store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
        )
        assert telemetry == {
            "load": 3.5,
            "free_gb": 10,
            "slots": 1,
            "pressure": "shedding",
            "shed_to": "worker2",
        }
        assert service.claim(
            "worker2", "take", {"load": 0.2, "free_gb": 10, "slots": 1}
        )
    finally:
        store.close()


def test_shed_peer_eligibility_rules(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        service = ExecutionService(ctrl)
        healthy = {"load": 0.2, "free_gb": 10, "slots": 1}
        pressured = {"load": 3.5, "free_gb": 10, "slots": 1}
        service.claim("worker2", "online", healthy)

        def assert_finishing(request):
            service.claim("worker1", request, pressured)
            telemetry = json.loads(
                store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
            )
            assert telemetry["pressure"] == "finishing_only"

        stale = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
        store.execute(
            "UPDATE workers SET last_heartbeat=? WHERE id='worker2'", (stale,)
        )
        assert_finishing("stale")

        service.claim("worker2", "restore-1", healthy)
        store.execute(
            "UPDATE workers SET telemetry_json=? WHERE id='worker2'",
            (json.dumps({**healthy, "load": 3.5, "pressure": "finishing_only"}),),
        )
        assert_finishing("pressured-peer")

        service.claim("worker2", "restore-2", healthy)
        store.execute(
            "UPDATE workers SET telemetry_json=? WHERE id='worker2'",
            (json.dumps({**healthy, "free_gb": 1, "pressure": "overloaded"}),),
        )
        assert_finishing("low-disk")

        service.claim("worker2", "restore-3", healthy)
        original_environments = ctrl.cfg.workers["worker2"]["environments"]
        ctrl.cfg.workers["worker2"]["environments"] = ["non-overlapping"]
        assert_finishing("no-overlap")
        ctrl.cfg.workers["worker2"]["environments"] = original_environments

        selected(ctrl)
        assert service.claim("worker2", "fill-peer", healthy)
        assert_finishing("full-peer")

        worker2 = ctrl.cfg.workers.pop("worker2")
        try:
            assert_finishing("self-is-not-peer")
        finally:
            ctrl.cfg.workers["worker2"] = worker2
    finally:
        store.close()


def test_load_shed_audit_once_per_transition_and_best_effort(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        service = ExecutionService(ctrl)
        service.claim("worker2", "online", {"load": 0.2, "free_gb": 10, "slots": 1})
        for request in ("one", "two"):
            service.claim("worker1", request, {"load": 3.5, "free_gb": 10, "slots": 1})
        assert (
            store.one("SELECT COUNT(*) FROM audit WHERE action='worker.load_shed'")[0]
            == 1
        )
        service.claim(
            "worker1", "healthy-transition", {"load": 0.2, "free_gb": 10, "slots": 1}
        )
        monkeypatch.setattr(
            store,
            "audit",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError("audit unavailable")),
        )
        assert (
            service.claim(
                "worker1", "best-effort", {"load": 3.5, "free_gb": 10, "slots": 1}
            )
            is None
        )
        telemetry = json.loads(
            store.one("SELECT telemetry_json FROM workers WHERE id='worker1'")[0]
        )
        assert telemetry["pressure"] == "shedding"
    finally:
        store.close()


def test_work_status_surfaces_finishing_only_pressure_blocker(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        wid = selected(ctrl)
        ExecutionService(ctrl).claim(
            "worker1", "pressured", {"load": 3.5, "free_gb": 10, "slots": 1}
        )
        status = ctrl.work_status(wid)
        assert status["dispatch_blocked"] and status["worker_pressure"]
    finally:
        store.close()


def test_work_status_no_pressure_blocker_when_any_worker_healthy(tmp_path, monkeypatch):
    ctrl, store = _controller(tmp_path, monkeypatch)
    try:
        wid = selected(ctrl)
        service = ExecutionService(ctrl)
        service.claim("worker1", "pressured", {"load": 3.5, "free_gb": 10, "slots": 1})
        service.claim("worker2", "healthy", {"load": 0.2, "free_gb": 10, "slots": 1})
        assert ctrl.work_status(wid)["dispatch_blocked"] == []
    finally:
        store.close()


def test_init_worker_generates_profile_tokens_and_snippet_without_leaking_secret(
    tmp_path,
):
    result = init_worker(
        "box-a",
        url="https://factory.example",
        config_path=_factory_toml(tmp_path / "factory.toml"),
    )
    profile = tomllib.loads(Path(result["worker_profile_path"]).read_text())
    secret = Path(result["tokens_path"]).read_text().split("=", 1)[1].strip()
    assert profile["worker_id"] == "box-a" and profile["accounts"]["project-codex"]
    assert len(secret) >= 48 and secret not in json.dumps(result)
    assert stat.S_IMODE(Path(result["tokens_path"]).stat().st_mode) == 0o600
    assert stat.S_IMODE(Path(result["worker_profile_path"]).stat().st_mode) == 0o644


def test_init_worker_validation_defaults_and_force(tmp_path):
    config = _factory_toml(tmp_path / "factory.toml")
    with pytest.raises(ValueError):
        init_worker("Bad ID", url="https://factory.example", config_path=config)
    with pytest.raises(ValueError):
        init_worker("box-a", url="http://factory.example", config_path=config)
    result = init_worker("box-a", url="http://localhost:8000", config_path=config)
    profile = tomllib.loads(Path(result["worker_profile_path"]).read_text())
    assert (
        profile["max_load"],
        profile["soft_load"],
        profile["min_free_gb"],
        profile["max_parallel"],
    ) == (4.0, 3.0, 2.0, 1)
    with pytest.raises(FileExistsError):
        init_worker("box-a", url="http://localhost:8000", config_path=config)
    init_worker("box-a", url="http://localhost:8000", config_path=config, force=True)


def test_cli_init_worker_flags(tmp_path, capsys):
    config = _factory_toml(tmp_path / "factory.toml")
    output = tmp_path / "remote.toml"
    args = build_parser().parse_args(
        [
            "init-worker",
            "box-a",
            "--url",
            "https://factory.example",
            "--config",
            str(config),
            "--output",
            str(output),
            "--state-dir",
            str(tmp_path / "state"),
            "--max-load",
            "2",
            "--soft-load",
            "1",
            "--min-free-gb",
            "3",
            "--max-parallel",
            "2",
            "--environment",
            "remote",
        ]
    )
    assert _dispatch(args) == 0
    printed = json.loads(capsys.readouterr().out)
    profile = tomllib.loads(output.read_text())
    assert profile["environments"] == ["remote"] and profile["max_parallel"] == 2
    snippet = tomllib.loads(printed["controller_toml_snippet"])
    assert snippet["workers"]["box-a"]["token_env"] == printed["token_env"]
