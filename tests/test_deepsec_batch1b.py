from __future__ import annotations

import json
from pathlib import Path

import pytest

from dark_factory.config import IntegrationCommand
from dark_factory.contracts import make_request
from dark_factory.controller import Controller
from dark_factory.pipeline import Stage, unprotected_steps
from dark_factory.store import Store


def _stages(argv: list[str]) -> dict[str, Stage]:
    return {"test": Stage(name="test", steps=[argv])}


@pytest.mark.parametrize(
    "argv",
    [
        ["pytest", "-c", "candidate.ini"],
        ["tool", "--config=candidate.ini"],
        ["tool", "--settings", "candidate.ini"],
    ],
)
def test_pipeline_protects_explicit_configuration_targets(argv):
    assert unprotected_steps(_stages(argv), ["factory"], {"candidate.ini"}) == [
        "candidate.ini"
    ]
    assert unprotected_steps(_stages(argv), ["candidate.ini"], {"candidate.ini"}) == []


@pytest.mark.parametrize("token", ["candidate.ini", "helpers"])
def test_pipeline_protects_any_tracked_positional_path(token):
    assert unprotected_steps(_stages(["tool", token]), [], {token}) == [token]
    assert unprotected_steps(_stages(["tool", token]), [], None) == []
    assert unprotected_steps(_stages(["tool", "--eval", token]), [], {token}) == []


def test_pipeline_does_not_treat_python_inline_code_as_a_config_path():
    assert unprotected_steps(_stages(["python", "-c", "pass"]), [], {"pass"}) == []


@pytest.mark.parametrize("command", ["source helpers && run", ". helpers && run"])
def test_pipeline_protects_sourced_shell_targets(command):
    assert unprotected_steps(_stages(["bash", "-c", command]), [], {"helpers"}) == [
        "helpers"
    ]
    assert (
        unprotected_steps(_stages(["bash", "-c", command]), ["helpers"], {"helpers"})
        == []
    )


@pytest.mark.parametrize(
    ("kind", "existing_field"),
    [
        ("generic", "event"),
        ("slack", "text"),
        ("discord", "content"),
        ("ntfy", "topic"),
    ],
)
def test_webhooks_carry_idempotency_key_in_header_and_body(
    monkeypatch, kind, existing_field
):
    from dark_factory.adapters.notify import webhook

    observed = {}

    class Response:
        status = 204

        def read(self, limit):
            return b""

        def close(self):
            return None

    class Opener:
        def open(self, request, timeout):
            observed["body"] = json.loads(request.data)
            observed["idempotency_key"] = request.get_header("X-idempotency-key")
            return Response()

    monkeypatch.setattr(webhook, "build_opener", lambda *handlers: Opener())
    item = {
        "event": "failed",
        "repo": "owner/repo",
        "entity_kind": "change",
        "entity_id": "wi_1",
        "title": "Broken build",
        "stage": "failed",
        "reason": "tests failed",
        "deep_link": "https://factory.example/operator/dashboard?work_item_id=wi_1",
    }
    assert webhook.handle(
        make_request("notify", item, "request-1"),
        "https://hooks.example/notify",
        kind,
    )["ok"]
    assert observed["idempotency_key"] == "request-1"
    assert observed["body"]["request_id"] == "request-1"
    assert existing_field in observed["body"]


@pytest.mark.parametrize(
    ("outcome", "expected_value"),
    [("reject", None), ("raise", "ambiguous")],
)
def test_notification_rejections_retry_but_exceptions_are_ambiguous(
    tmp_path, monkeypatch, outcome, expected_value
):
    from test_loop import cfg_for

    cfg = cfg_for(tmp_path)
    cfg.raw["notifications"] = {
        "enabled": True,
        "web_base_url": "https://factory.example",
    }
    cfg.commands["notify"] = IntegrationCommand("notify", ["notify"], 5)
    store = Store(tmp_path)
    ctrl = Controller(cfg, store, Path("src/dark_factory/agents/prompts"))
    wid = ctrl.intake_issues(
        [
            {
                "repo": cfg.repositories[0],
                "number": 92,
                "title": "Notify operator",
                "body": "",
                "is_root": True,
            }
        ]
    )[0]
    store.execute("UPDATE work_items SET status='failed' WHERE id=?", (wid,))
    attempts = 0

    def fail(*args):
        nonlocal attempts
        attempts += 1
        if outcome == "raise":
            raise TimeoutError("delivery status unknown")
        return {"ok": False, "error": "rejected"}

    monkeypatch.setattr(ctrl.runner, "run_json", fail)
    assert ctrl.notification_tick() == 0
    op = store.one("SELECT value FROM ops WHERE key LIKE 'notify:%'")
    assert (op["value"] if op else None) == expected_value
    assert ctrl.notification_tick() == 0
    assert attempts == (2 if outcome == "reject" else 1)
    store.close()
