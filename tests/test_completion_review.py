"""Tests for status-driven, token-light post-stop completion review."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from test_external_work import a_plan, build

from dark_factory.adapters.decision.completion_reviewer import (
    CompletionVerdict,
    compact_diff,
    evaluate_completion,
)
from dark_factory.adapters.harness.base import HarnessEvent, HarnessResult
from dark_factory.adapters.harness.fake import FakeHarness
from dark_factory.config import ConfigError, validate_raw
from dark_factory.subprocess_backends import (
    AgentStatus,
    BackendHandle,
    DirectBackend,
    HerdrBackend,
    RexBackend,
)
from dark_factory.worker import Worker


def _write_script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_herdr_and_rex_status_and_capture_parsing(tmp_path):
    herdr = _write_script(
        tmp_path / "herdr",
        """
case "$*" in
  *"agent get"*)
    echo '{"agent":{"state":"blocked","kind":"question","message":"Need DB name"}}'
    ;;
  *"pane read"*)
    echo "line1\nAsking question about DB name"
    ;;
  *"pane report-agent"*)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    hb = HerdrBackend(binary=str(herdr), session="df")
    st = hb.get_status("pane_42")
    assert st.state == "blocked"
    assert st.kind == "question"
    assert "DB name" in st.message
    assert "DB name" in hb.capture_output("pane_42", max_chars=200)
    assert hb.report_agent_state("pane_42", "working", "coder") is True

    rex = _write_script(
        tmp_path / "rex",
        """
case "$*" in
  *"program_status"*)
    echo '{"records":[{"state":"working","msg":"running"},{"state":"blocked","kind":"auth","msg":"SSO login required"}]}'
    ;;
  *"block capture"*)
    echo "Please authenticate via SSO"
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    rb = RexBackend(binary=str(rex), session="df", server="local")
    rst = rb.get_status("blk_99")
    assert rst.state == "blocked"
    assert rst.kind == "auth"
    assert "SSO login" in rst.message
    assert "SSO" in rb.capture_output("blk_99", max_chars=200)


def test_deterministic_short_circuits_use_zero_tokens():
    calls: list[dict] = []

    def fail_if_called(url, body, key):
        calls.append(body)
        raise AssertionError(
            "model should not be called on deterministic short-circuit"
        )

    model_cfg = {
        "enabled": True,
        "model": "gpt-4o-mini",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "auth_env": "OPENAI_API_KEY",
        "input_price": 0.15,
        "output_price": 0.60,
        "budget_cents": 10,
        "max_continuations": 2,
        "max_diff_chars": 6000,
        "max_output_chars": 2000,
        "max_output_tokens": 256,
        "min_confidence": 0.75,
    }

    # 1. Auth block -> escalate_human at 0 tokens.
    v_auth = evaluate_completion(
        config=model_cfg,
        criteria=["Make message return ready"],
        unfinished_tasks=[],
        diff_stat="1 file changed",
        diff_text="diff --git a/message.py b/message.py\n+x=1\n",
        output_tail="Enter password:",
        agent_status=AgentStatus(state="blocked", kind="auth", message="SSH key"),
        continuations_used=0,
        remaining_budget_cents=100,
        send=fail_if_called,
    )
    assert v_auth.verdict == "escalate_human"
    assert v_auth.cost_cents == 0 and v_auth.source == "deterministic"

    # 2. Empty diff with incomplete criteria -> continue at 0 tokens.
    v_empty = evaluate_completion(
        config=model_cfg,
        criteria=["Make message return ready"],
        unfinished_tasks=[],
        diff_stat="",
        diff_text="",
        output_tail="Done thinking.",
        agent_status=AgentStatus(state="done"),
        continuations_used=0,
        remaining_budget_cents=100,
        send=fail_if_called,
    )
    assert v_empty.verdict == "continue"
    assert v_empty.cost_cents == 0 and v_empty.source == "deterministic"

    # 3. Continuation cap reached -> complete at 0 tokens on clean exit.
    v_cap = evaluate_completion(
        config=model_cfg,
        criteria=["Make message return ready"],
        unfinished_tasks=[],
        diff_stat="1 file changed",
        diff_text="diff --git a/message.py b/message.py\n+x=1\n",
        output_tail="ok",
        agent_status=AgentStatus(state="done"),
        continuations_used=2,
        remaining_budget_cents=100,
        send=fail_if_called,
    )
    assert v_cap.verdict == "complete"
    assert v_cap.cost_cents == 0

    # 4. Model-free deterministic mode -> 0 tokens always.
    v_det = evaluate_completion(
        config={"enabled": True, "max_continuations": 2},
        criteria=["Make message return ready"],
        unfinished_tasks=[],
        diff_stat="1 file changed",
        diff_text="diff --git a/message.py b/message.py\n+return 'ready'\n",
        output_tail="done",
        agent_status=AgentStatus(state="done"),
        continuations_used=0,
        remaining_budget_cents=100,
        send=fail_if_called,
    )
    assert v_det.verdict == "complete"
    assert calls == []


def test_compact_diff_skips_lockfiles_and_model_verdict_is_bounded():
    noisy = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        + ("+huge-lock-line\n" * 50)
        + "diff --git a/message.py b/message.py\n+def message(): return 'ready'\n"
    )
    slim = compact_diff(noisy, max_chars=400)
    assert "[omitted]" in slim
    assert "huge-lock-line" not in slim
    assert "def message" in slim

    seen_bodies: list[dict] = []

    def fake_send(url, body, key):
        seen_bodies.append(body)
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "verdict": "continue",
                                "missing": ["return 'ready' from message()"],
                                "guidance": "Update message() in message.py to return 'ready'.",
                                "confidence": 0.92,
                            }
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 600, "completion_tokens": 45},
        }

    v = evaluate_completion(
        config={
            "enabled": True,
            "model": "gpt-4o-mini",
            "endpoint": "https://api.openai.com/v1/chat/completions",
            "auth_env": "OPENAI_API_KEY",
            "input_price": 0.15,
            "output_price": 0.60,
            "budget_cents": 10,
            "max_continuations": 2,
            "max_diff_chars": 4000,
            "max_output_chars": 1500,
            "max_output_tokens": 256,
            "min_confidence": 0.75,
        },
        criteria=["message() returns ready"],
        unfinished_tasks=[],
        diff_stat="message.py | 2 +-",
        diff_text="diff --git a/message.py b/message.py\n+# todo\n",
        output_tail="partial work done",
        agent_status=AgentStatus(state="done"),
        continuations_used=0,
        remaining_budget_cents=100,
        send=fake_send,
    )
    assert v.verdict == "continue"
    assert v.source == "model"
    assert v.cost_cents == 1
    assert seen_bodies[0]["max_tokens"] == 256
    assert seen_bodies[0]["temperature"] == 0


def test_worker_auto_continues_from_completion_review_and_finishes(
    tmp_path, monkeypatch
):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw.setdefault("continuation", {})["max_resumes"] = 0
    cfg.raw["completion_review"] = {"enabled": True, "max_continuations": 2}
    seen_prompts: list[str] = []
    coder_runs = {"n": 0}
    review_calls = {"n": 0}

    class PartialThenDoneHarness(FakeHarness):
        def start(self, prompt, workspace, extra=None):
            role = (extra or {}).get("role", "coder")
            if role != "coder":
                yield from super().start(prompt, workspace, extra)
                return
            seen_prompts.append(prompt)
            coder_runs["n"] += 1
            if coder_runs["n"] == 1:
                (Path(workspace) / "message.py").write_text(
                    'def message():\n    return "almost"\n'
                )
                out = json.dumps({"summary": "partial", "assumptions": []})
                self._last = HarnessResult(True, out, {"reported_cost": True}, None, 1)
                yield HarnessEvent("text", out)
                return
            assert "almost" in (Path(workspace) / "message.py").read_text()
            yield from super().start(prompt, workspace, extra)

    def fake_review(self, **kwargs):
        review_calls["n"] += 1
        if review_calls["n"] == 1:
            assert "almost" in kwargs["diff_text"]
            return CompletionVerdict(
                verdict="continue",
                missing=["message() still returns almost instead of ready"],
                guidance="Change message() in message.py to return 'ready'.",
                confidence=0.95,
                source="model",
                cost_cents=1,
                reason="message() returns almost",
            )
        return CompletionVerdict(
            verdict="complete",
            source="model",
            cost_cents=1,
            reason="all criteria satisfied",
        )

    monkeypatch.setattr(
        Worker, "_harness", lambda self, route=None: PartialThenDoneHarness()
    )
    monkeypatch.setattr(Worker, "_evaluate_completion", fake_review)
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            91,
            actor,
            "Auto continue completion review",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop()

        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert coder_runs["n"] == 2
        assert review_calls["n"] == 2
        assert "Change message() in message.py to return 'ready'." in seen_prompts[1]
        reviewer_costs = store.query(
            "SELECT amount_cents FROM costs WHERE root_id=? AND source='completion-reviewer'",
            (wid,),
        )
        assert sum(r["amount_cents"] for r in reviewer_costs) == 2
    finally:
        store.close()


def test_worker_escalates_blocked_auth_status_at_zero_tokens(tmp_path, monkeypatch):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw["completion_review"] = {
        "enabled": True,
        "max_continuations": 2,
        "status_poll_seconds": 1,
    }
    cfg.raw.setdefault("execution", {})["subprocess"] = {"backend": "rex"}

    class FakeBlockedRexBackend:
        name = "rex"

        def get_status(self, target_id: str) -> AgentStatus:
            return AgentStatus(
                state="blocked",
                kind="auth",
                message="Enter passphrase for key",
                source="rex",
            )

        def capture_output(self, target_id: str, max_chars: int = 2000) -> str:
            return "Enter passphrase for key /home/user/.ssh/id_ed25519:"

    class WaitingForAuthHarness(FakeHarness):
        def start(self, prompt, workspace, extra=None):
            role = (extra or {}).get("role", "coder")
            if role != "coder":
                yield from super().start(prompt, workspace, extra)
                return
            if extra and extra.get("on_handle"):
                extra["on_handle"](BackendHandle(backend="rex", target_id="blk_auth"))
            while not self._cancelled:
                yield HarnessEvent("heartbeat", "")
                os.sched_yield()

    monkeypatch.setattr(
        Worker, "_harness", lambda self, route=None: WaitingForAuthHarness()
    )
    monkeypatch.setattr(
        "dark_factory.worker.backend_for", lambda cfg: FakeBlockedRexBackend()
    )
    # Trigger immediate status poll without waiting 1s in unit test.
    cfg.raw["completion_review"]["status_poll_seconds"] = 0
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            92,
            actor,
            "Blocked auth escalation",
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
        row = store.one(
            "SELECT category,detail,outcome FROM interruptions WHERE root_id=?", (wid,)
        )
        assert row["category"] == "needs_attention"
        assert row["outcome"] == "asked"
        assert "authentication" in row["detail"]
        reviewer_costs = store.query(
            "SELECT amount_cents FROM costs WHERE root_id=? AND source='completion-reviewer'",
            (wid,),
        )
        assert reviewer_costs == []
    finally:
        store.close()


def test_completion_review_config_validation(tmp_path):
    cfg, store, _ = build(tmp_path)
    try:
        base = json.loads(json.dumps(cfg.raw))
        # Deterministic-only mode (enabled=True, no model) is valid.
        base["completion_review"] = {"enabled": True, "max_continuations": 2}
        parsed = validate_raw(base, tmp_path / "factory.toml", "d")
        assert parsed.completion_review["enabled"] is True
        assert parsed.completion_review["model"] == ""

        # Blocked region rejected.
        bad_region = json.loads(json.dumps(base))
        bad_region["completion_review"] = {
            "enabled": True,
            "model": "cheap-flash",
            "endpoint": "https://example.invalid/v1/chat/completions",
            "auth_env": "TEST_KEY",
            "provider": "openai",
            "region": "CN",
            "input_price": 0.1,
            "output_price": 0.4,
            "pricing_evidence": "docs",
        }
        with pytest.raises(ConfigError, match="blocked by geography policy"):
            validate_raw(bad_region, tmp_path / "factory.toml", "d")

        # Token cap > 512 rejected.
        bad_tokens = json.loads(json.dumps(base))
        bad_tokens["completion_review"] = {"enabled": True, "max_output_tokens": 1024}
        with pytest.raises(ConfigError, match="<= 512"):
            validate_raw(bad_tokens, tmp_path / "factory.toml", "d")

        # Plan brief cap > 12000 rejected.
        bad_plan = json.loads(json.dumps(base))
        bad_plan["completion_review"] = {"enabled": True, "max_plan_chars": 20000}
        with pytest.raises(ConfigError, match="<= 12000"):
            validate_raw(bad_plan, tmp_path / "factory.toml", "d")
    finally:
        store.close()


def test_question_answering_from_spec_plan_and_robust_default():
    seen_payloads: list[dict] = []

    def make_sender(verdict_obj: dict):
        def fake_send(url, body, key):
            seen_payloads.append(json.loads(body["messages"][1]["content"]))
            return {
                "choices": [{"message": {"content": json.dumps(verdict_obj)}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 40},
            }

        return fake_send

    model_cfg = {
        "enabled": True,
        "model": "gpt-4o-mini",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "auth_env": "OPENAI_API_KEY",
        "input_price": 0.15,
        "output_price": 0.60,
        "budget_cents": 10,
        "max_continuations": 2,
        "max_plan_chars": 120,
        "max_diff_chars": 4000,
        "max_output_chars": 1500,
        "max_output_tokens": 256,
        "min_confidence": 0.75,
    }

    # 1. Question answered from spec/plan (with max_plan_chars bounding).
    v_spec = evaluate_completion(
        config=model_cfg,
        plan_brief="SPEC: message() must return literal 'ready'. " + ("x" * 300),
        criteria=["message() returns ready"],
        unfinished_tasks=[],
        diff_stat="",
        diff_text="",
        output_tail="Question: Should message() return 'ok' or 'ready'?",
        agent_status=AgentStatus(
            state="blocked", kind="question", message="Return value?"
        ),
        continuations_used=0,
        remaining_budget_cents=100,
        send=make_sender(
            {
                "verdict": "continue",
                "answer_basis": "spec_plan",
                "missing": [],
                "guidance": "Per the approved plan, message() must return 'ready'.",
                "confidence": 0.96,
            }
        ),
    )
    assert v_spec.verdict == "continue"
    assert v_spec.answer_basis == "spec_plan"
    assert "ready" in v_spec.guidance
    assert len(seen_payloads[-1]["plan_brief"]) == 120

    # 2. Open implementation choice -> instruct most robust/strongest choice.
    v_robust = evaluate_completion(
        config=model_cfg,
        plan_brief="SPEC: Validate input payload.",
        criteria=["Reject invalid payloads"],
        unfinished_tasks=[],
        diff_stat="validator.py | 5 ++---",
        diff_text="diff --git a/validator.py b/validator.py\n+def validate(x): pass\n",
        output_tail="Question: Should I use strict schema validation or basic truthy check?",
        agent_status=AgentStatus(
            state="blocked", kind="question", message="Validation strategy?"
        ),
        continuations_used=0,
        remaining_budget_cents=100,
        send=make_sender(
            {
                "verdict": "continue",
                "answer_basis": "robust_default",
                "missing": [],
                "guidance": "Use strict schema validation with explicit typed errors (most robust choice).",
                "confidence": 0.91,
            }
        ),
    )
    assert v_robust.verdict == "continue"
    assert v_robust.answer_basis == "robust_default"
    assert "strict schema validation" in v_robust.guidance

    # 3. Deterministic-only (0-token) question nudges once, then escalates if blocked again.
    v_det_q1 = evaluate_completion(
        config={"enabled": True, "max_continuations": 2},
        plan_brief="SPEC: Implement ready message.",
        criteria=["message() returns ready"],
        unfinished_tasks=[],
        diff_stat="",
        diff_text="",
        output_tail="Which approach should I use?",
        agent_status=AgentStatus(state="blocked", kind="question", message="Approach?"),
        continuations_used=0,
        remaining_budget_cents=100,
    )
    assert v_det_q1.verdict == "continue"
    assert v_det_q1.answer_basis == "robust_default"
    assert v_det_q1.cost_cents == 0
    assert "most robust, strongest" in v_det_q1.guidance

    v_det_q2 = evaluate_completion(
        config={"enabled": True, "max_continuations": 2},
        plan_brief="SPEC: Implement ready message.",
        criteria=["message() returns ready"],
        unfinished_tasks=[],
        diff_stat="",
        diff_text="",
        output_tail="Still unsure",
        agent_status=AgentStatus(
            state="blocked", kind="question", message="Still unsure?"
        ),
        continuations_used=1,
        remaining_budget_cents=100,
    )
    assert v_det_q2.verdict == "escalate_human"
    assert v_det_q2.cost_cents == 0


def test_worker_answers_blocked_question_from_plan_and_completes(tmp_path, monkeypatch):
    cfg, store, ctrl = build(tmp_path)
    cfg.raw["completion_review"] = {
        "enabled": True,
        "max_continuations": 2,
        "status_poll_seconds": 0,
    }
    cfg.raw.setdefault("execution", {})["subprocess"] = {"backend": "rex"}
    seen_prompts: list[str] = []
    coder_runs = {"n": 0}

    class FakeQuestionRexBackend(DirectBackend):
        name = "rex"

        def get_status(self, target_id: str) -> AgentStatus:
            if coder_runs["n"] == 1:
                return AgentStatus(
                    state="blocked",
                    kind="question",
                    message="Use strict validation or simple stub?",
                    source="rex",
                )
            return AgentStatus(state="done", source="rex")

        def capture_output(self, target_id: str, max_chars: int = 2000) -> str:
            return "Question: Use strict validation or simple stub?"

    class QuestionThenDoneHarness(FakeHarness):
        def start(self, prompt, workspace, extra=None):
            role = (extra or {}).get("role", "coder")
            if role != "coder":
                yield from super().start(prompt, workspace, extra)
                return
            seen_prompts.append(prompt)
            coder_runs["n"] += 1
            if coder_runs["n"] == 1:
                if extra and extra.get("on_handle"):
                    extra["on_handle"](
                        BackendHandle(backend="rex", target_id="blk_question")
                    )
                while not self._cancelled:
                    yield HarnessEvent("heartbeat", "")
                    os.sched_yield()
                return
            yield from super().start(prompt, workspace, extra)

    seen_plan_briefs: list[str] = []

    def fake_review(self, **kwargs):
        seen_plan_briefs.append(kwargs.get("plan_brief", ""))
        if coder_runs["n"] == 1:
            return CompletionVerdict(
                verdict="continue",
                answer_basis="robust_default",
                guidance="Choose the most robust strict validation and return 'ready'.",
                confidence=0.93,
                source="model",
                cost_cents=1,
                reason="answered question with robust default",
            )
        return CompletionVerdict(
            verdict="complete",
            source="model",
            cost_cents=1,
            reason="done",
        )

    monkeypatch.setattr(
        Worker, "_harness", lambda self, route=None: QuestionThenDoneHarness()
    )
    monkeypatch.setattr(
        "dark_factory.worker.backend_for", lambda cfg: FakeQuestionRexBackend()
    )
    monkeypatch.setattr(Worker, "_evaluate_completion", fake_review)
    try:
        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0],
            93,
            actor,
            "Answer question from plan",
            "",
            execution_mode="factory",
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop()

        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert coder_runs["n"] == 2
        assert "Answer question from plan" in seen_plan_briefs[0]
        assert (
            "Choose the most robust strict validation and return 'ready'."
            in seen_prompts[1]
        )
    finally:
        store.close()
