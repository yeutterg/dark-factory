"""Deterministic role fixtures; executes no model calls."""

from __future__ import annotations

import json
from pathlib import Path

from dark_factory.adapters.harness.base import HarnessEvent, HarnessResult


class FakeHarness:
    name = "fake"

    def __init__(self, scripted=None, remediator_mode=None):
        self.scripted = scripted or {}
        self.remediator_mode = remediator_mode
        self._cancelled = False
        self._last = HarnessResult(False, "", {}, None)

    def start(self, prompt, workspace, extra=None):
        role = (extra or {}).get("role", "coder")
        self._cancelled = False
        yield HarnessEvent("start", f"fixture role={role}")
        if self._cancelled:
            return
        body = self.scripted.get(role)
        if callable(body):
            result = body(prompt, workspace, extra or {})
            if isinstance(result, HarnessResult):
                if result.output:
                    yield HarnessEvent("text", result.output)
                self._last = result
                return
            body = result
        if body is None:
            if role == "planner":
                body = json.dumps(
                    {
                        "why": "Complete the selected fixture outcome",
                        "what": "Return ready from message()",
                        "assumptions": ["Single repository; no deployment"],
                        "needs_input": [],
                        "acceptance": [
                            {
                                "id": "AC-01",
                                "description": "message() returns ready",
                                "checks": (extra or {}).get(
                                    "checks", ["fixture-check"]
                                ),
                                "manual_gates": [],
                            },
                            {
                                "id": "AC-02",
                                "description": "Canonical verification passes",
                                "checks": (extra or {}).get(
                                    "checks", ["fixture-check"]
                                ),
                                "manual_gates": [],
                            },
                        ],
                        "tasks": [
                            {
                                "description": "Update the message implementation",
                                "checks": (extra or {}).get(
                                    "checks", ["fixture-check"]
                                ),
                            }
                        ],
                        "test_instructions": [
                            "Run the canonical verification command",
                            "Inspect the exact candidate diff",
                        ],
                    }
                )
            elif role == "critic":
                body = json.dumps(
                    {
                        "passed": True,
                        "findings": [],
                        "summary": "Plan matches the bounded fixture requirements",
                    }
                )
            elif role == "reviewer":
                body = json.dumps(
                    {
                        "passed": True,
                        "findings": [],
                        "summary": "Candidate diff and check evidence match the fixture plan",
                        "criteria": [
                            {
                                "id": c["id"],
                                "status": "needs_manual"
                                if c["manual_gates"]
                                else "satisfied",
                                "evidence": ["check:" + name for name in c["checks"]],
                            }
                            for c in (extra or {}).get("criteria", [])
                        ],
                    }
                )
            elif role == "remediator":
                findings = (extra or {}).get("remediation_findings", [])
                mode = self.remediator_mode
                if mode is None:
                    decline = any(
                        "false positive" in str(finding.get("body") or "").lower()
                        for finding in findings
                    )
                    mode = "no_op" if decline else "change"
                if mode == "timeout":
                    raise TimeoutError("scripted remediator timed out")
                if mode == "malformed":
                    body = "not valid json"
                elif mode == "broken_check":
                    (Path(workspace) / "message.py").write_text(
                        'def message():\n    return "broken"\n'
                    )
                    body = json.dumps(
                        {
                            "summary": "Applied a change that breaks canonical checks",
                            "dispositions": [
                                {
                                    "thread_id": finding["thread_id"],
                                    "disposition": "applied",
                                    "reason": "Applied scripted broken change.",
                                }
                                for finding in findings
                            ],
                        }
                    )
                elif mode == "scope_violation":
                    (Path(workspace) / "verify.py").write_text("assert True\n")
                    body = json.dumps(
                        {
                            "summary": "Touched a protected verification file",
                            "dispositions": [
                                {
                                    "thread_id": finding["thread_id"],
                                    "disposition": "applied",
                                    "reason": "Modified protected file.",
                                }
                                for finding in findings
                            ],
                        }
                    )
                elif mode == "needs_human":
                    body = json.dumps(
                        {
                            "summary": "Escalated findings to human operator",
                            "dispositions": [
                                {
                                    "thread_id": finding["thread_id"],
                                    "disposition": "needs_human",
                                    "reason": "Requires a human design decision.",
                                }
                                for finding in findings
                            ],
                        }
                    )
                elif mode == "commit_change":
                    from dark_factory.adapters.git.local import git

                    (Path(workspace) / "message.py").write_text(
                        'def message():\n    """Committed directly by remediator."""\n    return "ready"\n'
                    )
                    git(workspace, "add", "message.py")
                    git(workspace, "commit", "-m", "Remediator direct commit")
                    body = json.dumps(
                        {
                            "summary": "Committed remediation change directly",
                            "dispositions": [
                                {
                                    "thread_id": finding["thread_id"],
                                    "disposition": "applied",
                                    "reason": "Committed fix directly in workspace.",
                                }
                                for finding in findings
                            ],
                        }
                    )
                else:
                    if mode in {"change", "fenced"}:
                        (Path(workspace) / "message.py").write_text(
                            'def message():\n    """Return the fixture state."""\n    return "ready"\n'
                        )
                    payload = json.dumps(
                        {
                            "summary": "Evaluated the requested fixture remediation",
                            "dispositions": [
                                {
                                    "thread_id": finding["thread_id"],
                                    "disposition": "declined"
                                    if mode == "no_op"
                                    else "applied",
                                    "reason": (
                                        "The fixture marks this finding as a false positive."
                                        if mode == "no_op"
                                        else "Updated the candidate implementation."
                                    ),
                                }
                                for finding in findings
                            ],
                        }
                    )
                    body = f"```json\n{payload}\n```" if mode == "fenced" else payload
            else:
                (Path(workspace) / "message.py").write_text(
                    'def message():\n    return "ready"\n'
                )
                body = json.dumps(
                    {
                        "summary": "Updated message.py in the isolated fixture repository",
                        "assumptions": [
                            "The configured canonical check defines the requested fixture behavior."
                        ],
                    }
                )
        yield HarnessEvent("text", body)
        self._last = HarnessResult(
            True, body, {"input": 10, "output": 20}, "fake-session", cost_cents=1
        )

    def wait(self):
        if self._cancelled:
            return HarnessResult(False, "", {}, None, error="cancelled")
        return self._last

    def cancel(self):
        self._cancelled = True
