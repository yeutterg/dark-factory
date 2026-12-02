"""Tests for direct TUI launch and MCP ui_open (Rex/Herdr TUI tab & browser GUI)."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_loop import cfg_for
from test_tui import FixtureTransport

from dark_factory import cli, mcp, operator_commands
from dark_factory.control.base import ControllerError
from dark_factory.controller import Controller
from dark_factory.store import Store
from dark_factory.ui import launcher
from dark_factory.ui.app import DarkFactoryApp, IssueScreen, OverviewScreen


def cfg(backend="direct", host="0.0.0.0", port=8080):
    return SimpleNamespace(
        api_host=host,
        api_port=port,
        source_path=Path("/tmp/factory.toml"),
        subprocess={
            "backend": backend,
            "scope": "project",
            "keep_open": False,
            "rex": {
                "binary": "rex",
                "session": "df",
                "server": "",
                "window": "",
                "autostart": False,
            },
            "herdr": {
                "binary": "herdr",
                "session": "df",
                "workspace": "df",
                "machine": "",
            },
        },
    )


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_mcp_definitions_and_operator_command_include_ui_open():
    definition = next(item for item in mcp.definitions() if item["name"] == "ui_open")
    assert set(definition["inputSchema"]["properties"]) == {
        "mode",
        "work_item_id",
        "backend",
    }
    cmd = operator_commands.COMMANDS["ui-open"]
    assert cmd.contributor is True
    assert cmd.params == ("mode", "work_item_id", "backend")


def test_cli_tui_and_ui_open_parsers():
    parser = cli.build_parser()
    a1 = parser.parse_args(["--config", "f.toml", "tui"])
    assert a1.cmd == "tui" and a1.work_item_id is None
    a2 = parser.parse_args(["--config", "f.toml", "tui", "wi_abc123"])
    assert a2.cmd == "tui" and a2.work_item_id == "wi_abc123"
    a3 = parser.parse_args(
        [
            "--config",
            "f.toml",
            "ui-open",
            "--mode",
            "gui",
            "--work-item",
            "wi_abc123",
            "--backend",
            "rex",
        ]
    )
    assert a3.cmd == "ui-open"
    assert a3.mode == "gui"
    assert a3.work_item_id == "wi_abc123"
    assert a3.backend == "rex"


def test_mcp_dispatch_ui_open_calls_transport(monkeypatch, capsys):
    seen = []

    class DummyTransport:
        def command(self, name, arguments, actor):
            seen.append((name, arguments, actor))
            return {"opened": True, "mode": "tui", "backend": "rex", "target_id": "b1"}

    req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "ui_open",
                "arguments": {"mode": "tui", "work_item_id": "wi_1", "backend": "rex"},
            },
        }
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(req + "\n"))
    mcp.serve(DummyTransport(), actor="mcp-tester")
    assert seen == [
        (
            "ui-open",
            {"mode": "tui", "work_item_id": "wi_1", "backend": "rex"},
            "mcp-tester",
        )
    ]
    out = json.loads(capsys.readouterr().out.strip())
    assert out["result"]["structuredContent"]["target_id"] == "b1"


def test_open_ui_tui_rex_invokes_focus_and_omits_secrets(monkeypatch):
    calls = []
    fake = SimpleNamespace(
        window="",
        _ensure_session=lambda: "df",
        _run=lambda args: calls.append(args) or completed('{"block_id":"block_1"}'),
    )
    monkeypatch.setattr(launcher, "backend_for", lambda *a, **k: fake)
    monkeypatch.setattr(launcher, "RexBackend", type(fake))
    result = launcher.open_ui(cfg("rex"), work_item_id="wi_1")
    assert result == {
        "opened": True,
        "mode": "tui",
        "backend": "rex",
        "target_id": "block_1",
        "session": "df",
        "work_item_id": "wi_1",
    }
    assert {"--shell=none", "--focus=true", "--json", "tui", "wi_1"} <= set(calls[0])
    assert not any(
        "token" in arg.lower() or "secret" in arg.lower() for arg in calls[0]
    )


def test_open_ui_rex_raises_on_failure_or_missing_block_id(monkeypatch):
    fake_err = SimpleNamespace(
        window="",
        _ensure_session=lambda: "df",
        _run=lambda args: completed("", returncode=1, stderr="server down"),
    )
    monkeypatch.setattr(launcher, "backend_for", lambda *a, **k: fake_err)
    monkeypatch.setattr(launcher, "RexBackend", type(fake_err))
    with pytest.raises(RuntimeError, match="server down"):
        launcher.open_ui(cfg("rex"))

    fake_empty = SimpleNamespace(
        window="",
        _ensure_session=lambda: "df",
        _run=lambda args: completed("{}", returncode=0),
    )
    monkeypatch.setattr(launcher, "backend_for", lambda *a, **k: fake_empty)
    monkeypatch.setattr(launcher, "RexBackend", type(fake_empty))
    with pytest.raises(RuntimeError, match="rex failed to open TUI"):
        launcher.open_ui(cfg("rex"))


def test_open_ui_tui_herdr_creates_focused_workspace_and_pane_list_fallback(
    monkeypatch,
):
    calls = []
    replies = iter(
        [
            completed('{"workspace_id":"ws_1"}'),
            completed('[{"pane_id":"pane_1"}]'),
            completed(),
            completed(),
        ]
    )
    fake = SimpleNamespace(
        session="df",
        _run=lambda args: calls.append(args) or next(replies),
    )
    monkeypatch.setattr(launcher, "backend_for", lambda *a, **k: fake)
    monkeypatch.setattr(launcher, "HerdrBackend", type(fake))
    result = launcher.open_ui(cfg("herdr"), work_item_id="wi_1")
    assert result == {
        "opened": True,
        "mode": "tui",
        "backend": "herdr",
        "target_id": "pane_1",
        "session": "df",
        "work_item_id": "wi_1",
    }
    assert calls[0][:3] == ["workspace", "create", "--focus"]
    assert calls[1] == ["pane", "list", "--workspace", "ws_1"]
    assert calls[2][:3] == ["pane", "run", "pane_1"]
    assert calls[3][:3] == ["pane", "rename", "pane_1"]


def test_open_ui_tui_direct_returns_command_hint():
    result = launcher.open_ui(cfg(), work_item_id="wi_1")
    assert result["opened"] is False
    assert result["backend"] == "direct"
    assert result["reason"]
    assert result["command"][-2:] == ["tui", "wi_1"]


def test_open_ui_gui_popen_detached_and_webbrowser_fallback_and_ipv6(monkeypatch):
    popens = []
    monkeypatch.setattr(launcher.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        launcher.subprocess,
        "Popen",
        lambda argv, **kwargs: popens.append((argv, kwargs)),
    )
    r1 = launcher.open_ui(cfg(host="::", port=9000), mode="gui", work_item_id="wi_1")
    assert r1["url"] == "http://[::1]:9000/#item=wi_1"
    assert r1["opened"] is True
    assert popens[0][0][1] == "http://[::1]:9000/#item=wi_1"
    assert popens[0][1]["start_new_session"] is True
    assert popens[0][1]["stdin"] == subprocess.DEVNULL
    assert popens[0][1]["stdout"] == subprocess.DEVNULL
    assert popens[0][1]["stderr"] == subprocess.DEVNULL

    opened = []
    monkeypatch.setattr(launcher.shutil, "which", lambda name: None)
    monkeypatch.setattr(launcher.webbrowser, "open_new_tab", opened.append)
    r2 = launcher.open_ui(
        cfg(host="0.0.0.0", port=8080), mode="gui", work_item_id="wi_1"
    )
    assert r2["url"] == "http://127.0.0.1:8080/#item=wi_1"
    assert r2["launcher"] == "webbrowser"
    assert opened == [r2["url"]]
    assert "^#item=([^&]+)$" in Path("src/dark_factory/ui/static/app.js").read_text()


def test_open_ui_rejects_invalid_mode_and_backend():
    with pytest.raises(ValueError):
        launcher.open_ui(cfg(), mode="bad")
    with pytest.raises(ValueError):
        launcher.open_ui(cfg(), backend="bad")


def test_controller_ui_open_validates_work_item_and_audits(tmp_path, monkeypatch):
    real_cfg = cfg_for(tmp_path)
    store = Store(real_cfg.state_dir)
    try:
        ctrl = Controller(real_cfg, store, Path("src/dark_factory/agents/prompts"))
        wid = ctrl.work_start(
            "yeutterg/dark-factory",
            999,
            "contributor",
            title="UI launch test",
            body="Verify real controller ui_open wiring",
            execution_mode="factory",
            local=True,
        )["work_item_id"]
        monkeypatch.setattr(
            launcher,
            "open_ui",
            lambda *a, **k: {"opened": False, "backend": "direct"},
        )
        with pytest.raises(ControllerError, match="work item not found"):
            ctrl.ui_open(work_item_id="wi_missing", actor="alice")
        result = ctrl.ui_open(work_item_id=wid, actor="alice")
        assert result["backend"] == "direct"
        row = store.one(
            "SELECT actor, payload_json FROM audit WHERE action='ui.open' ORDER BY rowid DESC LIMIT 1"
        )
        assert row is not None and row["actor"] == "alice"
        assert json.loads(row["payload_json"]) == {
            "mode": "tui",
            "backend": "direct",
            "work_item_id": wid,
            "opened": False,
        }
    finally:
        store.close()


def test_dark_factory_app_initial_work_item_id_fetches_detail_and_opens_issue_screen():
    transport = FixtureTransport()
    seen_details: list[str | None] = []
    original = transport.snapshot

    def tracking_snapshot(detail_id=None):
        seen_details.append(detail_id)
        return original(detail_id)

    transport.snapshot = tracking_snapshot  # type: ignore[method-assign]

    async def exercise():
        app = DarkFactoryApp(transport, initial_work_item_id="work_1")
        async with app.run_test() as pilot:
            await pilot.pause()
            assert seen_details and seen_details[0] == "work_1"
            assert isinstance(app.screen_stack[-2], OverviewScreen)
            assert isinstance(app.screen, IssueScreen)
            assert app.screen.work_item_id == "work_1"

    asyncio.run(exercise())
