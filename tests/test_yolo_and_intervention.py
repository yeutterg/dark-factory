"""Tests for coding-agent yolo mode flags and live operator intervention."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from test_external_work import a_plan, build
from test_subprocess_backends import _write_fake_herdr, _write_fake_rex

from dark_factory.adapters.harness.base import HarnessEvent
from dark_factory.adapters.harness.claude_code import ClaudeCodeHarness
from dark_factory.adapters.harness.fake import FakeHarness
from dark_factory.controller import ControllerError
from dark_factory.mcp import definitions
from dark_factory.operator_commands import COMMANDS
from dark_factory.runner import CommandRunner
from dark_factory.subprocess_backends import HerdrBackend, RexBackend
from dark_factory.worker import Worker


def test_claude_code_runs_in_yolo_bypass_mode_with_read_only_tools(
    tmp_path, monkeypatch
):
    seen_argvs: list[list[str]] = []

    def fake_supervise(self, argv, *args, **kwargs):
        seen_argvs.append(argv)
        if argv[-2:] == ["auth", "status"]:
            return (
                0,
                json.dumps(
                    {
                        "loggedIn": True,
                        "authMethod": "oauth_token",
                        "apiProvider": "firstParty",
                    }
                ).encode(),
                b"",
            )
        return 1, b"", b"stop"

    monkeypatch.setattr(CommandRunner, "supervise", fake_supervise)
    rt = tmp_path / "rt"
    rt.mkdir()
    harness = ClaudeCodeHarness("claude")
    list(
        harness.start(
            "Plan work",
            tmp_path,
            {
                "role": "planner",
                "runtime": rt,
                "env": {
                    "HOME": str(tmp_path),
                    "TEST_CLAUDE": "sk-ant-oat01-fixture",
                },
                "prefix": ["sandbox"],
                "budget_cents": 20,
                "timeout_seconds": 10,
                "max_output_bytes": 10_000,
                "route": {
                    "provider": "claude-subscription",
                    "endpoint": "https://api.anthropic.com",
                    "model": "claude-opus-4-5-20251101",
                    "auth_env": "TEST_CLAUDE",
                    "evidence_kind": "simulation",
                },
            },
        )
    )
    assert len(seen_argvs) == 2
    run_argv = seen_argvs[1]
    assert "--restricted" in run_argv
    assert "--dangerously-skip-permissions" not in run_argv
    assert run_argv[run_argv.index("--permission-mode") + 1] == "dontAsk"
    assert run_argv[run_argv.index("--tools") + 1] == "Glob,Grep,Read"


def test_rex_extract_block_id_multiline_block_ids_and_fenced_json_with_prose():
    from dark_factory.control.roles import strip_json_fences
    from dark_factory.subprocess_backends.rex import _extract_block_id

    pretty = (
        '{\n  "window_id": "window:1",\n  "block_ids": [\n    "block:abc-123"\n  ]\n}\n'
    )
    assert _extract_block_id(pretty) == "block:abc-123"

    raw = 'I have enough context. Here is the plan:\n\n```json\n{"ok": true}\n```\n'
    assert json.loads(strip_json_fences(raw)) == {"ok": True}


def test_live_operator_intervention_checkpoints_resumes_and_completes(
    tmp_path, monkeypatch
):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("continuation", {})["max_resumes"] = 0
    seen_prompts: list[str] = []
    attempt_calls = {"coder": 0}
    started_first = threading.Event()

    class IntervenableHarness(FakeHarness):
        def start(self, prompt, workspace, extra=None):
            role = (extra or {}).get("role", "coder")
            if role != "coder":
                yield from super().start(prompt, workspace, extra)
                return
            seen_prompts.append(prompt)
            attempt_calls["coder"] += 1
            if attempt_calls["coder"] == 1:
                # Write partial work to an allowed file, then stall until intervention cancels it.
                (Path(workspace) / "message.py").write_text("# partial-in-progress\n")
                started_first.set()
                while not self._cancelled:
                    yield HarnessEvent("heartbeat", "")
                    time.sleep(0.02)
                return
            # Second attempt must see restored partial file + operator intervention message!
            assert (
                Path(workspace) / "message.py"
            ).read_text() == "# partial-in-progress\n"
            yield from super().start(prompt, workspace, extra)

    monkeypatch.setattr(
        Worker, "_harness", lambda self, route=None: IntervenableHarness()
    )
    try:
        # Operator-only surface check.
        assert "intervene" not in {t["name"] for t in definitions()}
        assert COMMANDS["intervene"].contributor is False

        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            81,
            actor,
            "Live intervene",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")

        t = threading.Thread(target=worker.run_loop, daemon=True)
        t.start()
        assert started_first.wait(timeout=5.0)

        # Intervene while the coder attempt is actively running (even with max_resumes=0!).
        res = ctrl.intervene(
            wid, "Keep going and make message() return ready", "human-tester"
        )
        assert res["mode"] == "live_checkpoint_resume"
        t.join(timeout=10.0)
        assert not t.is_alive()

        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert attempt_calls["coder"] == 2
        assert len(seen_prompts) == 2
        assert "operator_interventions" in seen_prompts[1]
        assert "Keep going and make message() return ready" in seen_prompts[1]
    finally:
        store.close()


def test_intervene_on_interrupted_item_resumes_with_guidance(tmp_path, monkeypatch):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("continuation", {})["max_resumes"] = 0
    seen_prompts: list[str] = []
    calls = {"coder": 0}

    class TimeoutOnceHarness(FakeHarness):
        def start(self, prompt, workspace, extra=None):
            role = (extra or {}).get("role", "coder")
            if role != "coder":
                yield from super().start(prompt, workspace, extra)
                return
            seen_prompts.append(prompt)
            calls["coder"] += 1
            if calls["coder"] == 1:
                raise TimeoutError("timed out")
            yield from super().start(prompt, workspace, extra)

    monkeypatch.setattr(
        Worker, "_harness", lambda self, route=None: TimeoutOnceHarness()
    )
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            82,
            actor,
            "Interrupted intervene",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop(1)
        ctrl.settle_interruptions()
        assert ctrl.work_status(wid, actor)["status"] == "interrupted"

        res = ctrl.intervene(wid, "Unblock and finish quickly", "human-tester")
        assert res["mode"] == "resume_interrupted"
        worker.run_loop()
        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert "Unblock and finish quickly" in seen_prompts[-1]

        # Terminal items reject intervention.
        sha = ctrl.work_status(wid, actor)["candidate"]
        ctrl.record_manual_gate(
            wid, "Inspect candidate diff", sha, "human-tester", "ok"
        )
        ctrl.accept(wid, "human-tester")
        with pytest.raises(ControllerError, match="terminal"):
            ctrl.intervene(wid, "Too late", "human-tester")
    finally:
        store.close()


def test_herdr_and_rex_send_input_commands(tmp_path):
    h_bin, h_log = _write_fake_herdr(tmp_path, online=True)
    r_bin, r_log = _write_fake_rex(tmp_path, online=True)

    hb = HerdrBackend(binary=str(h_bin), session="df")
    assert hb.send_input("pane_1", "continue\n") is True
    assert "send-text" in h_log.read_text()

    rb = RexBackend(binary=str(r_bin), session="df", server="local")
    assert rb.send_input("blk_1", "continue\n") is True
    assert "send" in r_log.read_text()
