from __future__ import annotations

from pathlib import Path

from dark_factory.config import IntegrationCommand
from dark_factory.contracts import make_request
from dark_factory.controller import Controller
from dark_factory.store import Store


def test_notifications_are_deduplicated_and_failures_are_retryable(
    tmp_path, monkeypatch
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
                "number": 91,
                "title": "Needs a decision",
                "body": "",
                "is_root": True,
            }
        ]
    )[0]
    store.execute("UPDATE work_items SET status='awaiting_approval' WHERE id=?", (wid,))
    payloads = []

    def deliver(argv, operation, payload, request_id, timeout_seconds):
        payloads.append(payload)
        return {"ok": True, "evidence": {"delivered": True}}

    monkeypatch.setattr(ctrl.runner, "run_json", deliver)
    assert ctrl.notification_tick() == 1
    assert ctrl.notification_tick() == 0
    assert payloads[0]["event"] == "needs_human"
    assert payloads[0]["deep_link"].endswith(f"work_item_id={wid}")

    store.execute("UPDATE work_items SET status='failed' WHERE id=?", (wid,))
    attempts = 0

    def reject_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"ok": False, "error": "rejected"}
        return {"ok": True, "evidence": {"delivered": True}}

    monkeypatch.setattr(ctrl.runner, "run_json", reject_once)
    assert ctrl.notification_tick() == 0
    assert ctrl.notification_tick() == 1
    assert attempts == 2

    store.execute("UPDATE work_items SET status='interrupted' WHERE id=?", (wid,))
    attempts = 0

    def ambiguous(*args):
        nonlocal attempts
        attempts += 1
        raise OSError("delivery status unknown")

    monkeypatch.setattr(ctrl.runner, "run_json", ambiguous)
    assert ctrl.notification_tick() == 0
    assert ctrl.notification_tick() == 0
    assert attempts == 1
    assert (
        store.one("SELECT value FROM ops WHERE value='ambiguous'")["value"]
        == "ambiguous"
    )
    store.close()


def test_webhook_adapter_maps_slack_payload_without_following_redirects(monkeypatch):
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
            observed["body"] = __import__("json").loads(request.data)
            observed["timeout"] = timeout
            return Response()

    monkeypatch.setattr(webhook, "build_opener", lambda *handlers: Opener())
    event = {
        "event": "failed",
        "repo": "owner/repo",
        "entity_kind": "change",
        "entity_id": "wi_1",
        "title": "Broken build",
        "stage": "failed",
        "reason": "tests failed",
        "deep_link": "https://factory.example/operator/dashboard?work_item_id=wi_1",
    }
    result = webhook.handle(
        make_request("notify", event, "request-1"),
        "https://hooks.example/notify",
        "slack",
    )
    assert result["ok"] is True
    assert "Broken build" in observed["body"]["text"]
    assert observed["timeout"] == 10.0
