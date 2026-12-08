from __future__ import annotations

import copy
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from test_loop import cfg_for

from dark_factory.adapters.decision.task_supervisor import handle
from dark_factory.adapters.git.local import capture, git
from dark_factory.config import ConfigError, validate_raw
from dark_factory.contracts import ContractError
from dark_factory.control.release import ReleaseMixin
from dark_factory.execution.service import ExecutionService
from dark_factory.store import Store


def test_capture_treats_rename_from_protected_path_as_delete_and_add(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "protected.txt").write_text("secret")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "allowed").mkdir()
    (repo / "protected.txt").rename(repo / "allowed" / "moved.txt")

    result = capture(repo, base, ["allowed"], ["protected.txt"])

    assert "protected.txt" in result["scope_violations"]
    assert set(result["changed_paths"]) == {"protected.txt", "allowed/moved.txt"}


@pytest.mark.parametrize("privileged_role", ["operator", "contributor"])
def test_worker_token_cannot_equal_privileged_credentials(
    tmp_path, monkeypatch, privileged_role
):
    cfg = cfg_for(tmp_path / "state")
    raw = copy.deepcopy(cfg.raw)
    token = "shared-credential-" + "x" * 32
    raw["runtime"]["operator_token_env"] = "TEST_OPERATOR_TOKEN"
    raw["runtime"]["contributor_token_env"] = "TEST_CONTRIBUTOR_TOKEN"
    raw["workers"] = {
        "worker": {"token_env": "TEST_WORKER_TOKEN", "environments": ["local"]}
    }
    privileged_tokens = {
        "operator": (
            token if privileged_role == "operator" else "operator-" + "o" * 32
        ),
        "contributor": (
            token if privileged_role == "contributor" else "contributor-" + "c" * 32
        ),
    }
    monkeypatch.setenv("TEST_OPERATOR_TOKEN", privileged_tokens["operator"])
    monkeypatch.setenv("TEST_CONTRIBUTOR_TOKEN", privileged_tokens["contributor"])
    monkeypatch.setenv("TEST_WORKER_TOKEN", token)
    with pytest.raises(ConfigError, match="worker credentials"):
        validate_raw(raw, cfg.source_path, "digest")

    worker_cfg = SimpleNamespace(
        workers={"worker": {"token_env": "TEST_WORKER_TOKEN"}},
        operator_token="operator-" + "o" * 32,
        contributor_token=token,
    )
    service = ExecutionService(SimpleNamespace(cfg=worker_cfg, store=None))
    assert service.authenticate("worker", token) is False


class _ReleaseHarness:
    release_retry = ReleaseMixin.release_retry
    _maybe_ready_to_promote = ReleaseMixin._maybe_ready_to_promote

    def __init__(self, store):
        self.store = store

    def _require_human(self, *_args):
        return None

    def _lock(self, _rid):
        return nullcontext()

    def _release(self, rid):
        return self.store.one("SELECT * FROM releases WHERE id=?", (rid,))

    def release_status(self, rid):
        return {"status": self._release(rid)["status"]}

    def _pipeline_of(self, _release):
        verify = SimpleNamespace(manual=["device"])
        return SimpleNamespace(
            releases={"prod": SimpleNamespace(stages={"verify": verify})}
        )


def test_release_confirmations_are_digest_bound_and_purged_on_retry(tmp_path):
    store = Store(tmp_path / "state")
    try:
        store.execute(
            "INSERT INTO releases(id,repo,kind,branch,commit_sha,status,pipeline_json,"
            "package_digest,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "rel",
                "org/repo",
                "prod",
                "main",
                "abc",
                "verifying",
                "{}",
                "new",
                "op",
                "now",
            ),
        )
        store.execute(
            "INSERT INTO release_confirmations(release_id,item,actor,at,evidence,package_digest) "
            "VALUES (?,?,?,?,?,?)",
            ("rel", "device", "ada", "now", "ok", "old"),
        )
        harness = _ReleaseHarness(store)
        harness._maybe_ready_to_promote("rel")
        assert harness._release("rel")["status"] == "verifying"

        store.execute("UPDATE releases SET status='failed' WHERE id='rel'")
        store.execute(
            "INSERT INTO release_stages(release_id,stage,status,evidence_json) VALUES (?,?,?,?)",
            ("rel", "verify", "failed", "{}"),
        )
        harness.release_retry("rel", "greg")
        assert (
            store.one("SELECT 1 FROM release_confirmations WHERE release_id='rel'")
            is None
        )
    finally:
        store.close()


def _supervisor_request(limits, padding=""):
    return {
        "contract_version": 1,
        "request_id": "request",
        "operation": "reconcile_tasks",
        "input": {"root_id": "root", "padding": padding, "limits": limits},
    }


def _reply(input_tokens=1, output_tokens=1):
    return {
        "choices": [{"message": {"content": json.dumps({})}}],
        "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens},
    }


@pytest.mark.parametrize(
    "limits",
    [
        {"max_output_tokens": 10, "max_cost_cents": 1},
        {"max_input_tokens": 10, "max_output_tokens": 10},
        {"max_input_tokens": 0, "max_output_tokens": 10, "max_cost_cents": 1},
    ],
)
def test_supervisor_requires_positive_input_and_cost_limits(limits):
    with pytest.raises(ContractError):
        handle(
            _supervisor_request(limits),
            "key",
            "model",
            "url",
            0,
            0,
            lambda *_: _reply(),
        )


def test_supervisor_enforces_pre_and_post_send_limits():
    limits = {"max_input_tokens": 100, "max_output_tokens": 10, "max_cost_cents": 1}
    with pytest.raises(ContractError, match="serialized prompt"):
        handle(_supervisor_request(limits, "x" * 500), "key", "model", "url", 0, 0)
    with pytest.raises(ContractError, match="worst-case"):
        handle(_supervisor_request(limits), "key", "model", "url", 100_000, 0)
    with pytest.raises(ContractError, match="input usage"):
        handle(
            _supervisor_request(limits),
            "key",
            "model",
            "url",
            0,
            0,
            lambda *_: _reply(input_tokens=101),
        )
    with pytest.raises(ContractError, match="output usage"):
        handle(
            _supervisor_request(limits),
            "key",
            "model",
            "url",
            0,
            0,
            lambda *_: _reply(output_tokens=11),
        )
