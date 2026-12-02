"""Validate structured planner, critic and reviewer output against approved scope."""

from __future__ import annotations

import json
import re

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def strip_json_fences(output: str) -> str:
    """Extract structured JSON from raw text or a markdown code fence (even with leading prose)."""
    text = output.strip()
    if text.startswith("```") and text.endswith("```"):
        return "\n".join(text.splitlines()[1:-1]).strip()
    if not text.startswith("{"):
        matches = _FENCED_JSON_RE.findall(text)
        for candidate in reversed(matches):
            body = candidate.strip()
            if body.startswith("{") and body.endswith("}"):
                return body
    return text


def parse_remediator(output: str, expected_thread_ids: set[str]) -> list[dict]:
    """Validate structured remediator JSON output and per-thread dispositions."""
    try:
        report = json.loads(strip_json_fences(output))
    except ValueError as exc:
        raise ValueError("remediator output must be a JSON object") from exc
    if not isinstance(report, dict) or not isinstance(report.get("dispositions"), list):
        raise ValueError("remediator dispositions are required")
    dispositions = report["dispositions"]
    seen: set[str] = set()
    clean: list[dict] = []
    for disposition in dispositions:
        if not isinstance(disposition, dict):
            raise ValueError("remediator disposition must be an object")
        thread_id = str(disposition.get("thread_id") or "")
        outcome = disposition.get("disposition")
        reason = disposition.get("reason")
        if (
            thread_id not in expected_thread_ids
            or thread_id in seen
            or outcome not in {"applied", "declined", "needs_human"}
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ValueError("invalid or incomplete remediator disposition")
        seen.add(thread_id)
        clean.append(
            {
                "thread_id": thread_id,
                "disposition": outcome,
                "reason": reason.strip(),
            }
        )
    if seen != expected_thread_ids:
        raise ValueError("every remediation finding needs a disposition")
    return clean


class BlockingQuestionError(ValueError):
    """Raised when a planner emits one or more blocking operator questions."""

    def __init__(self, questions: list[dict], parsed: dict) -> None:
        self.questions = questions
        self.parsed = parsed
        summary = "; ".join(
            str(q.get("question") or "").strip() for q in questions if q.get("question")
        )[:500]
        detail = (
            f"blocking question requires operator decision and replan: {summary}"
            if summary
            else "blocking question requires operator decision and replan"
        )
        super().__init__(detail)


def parse_role(kind, output, snapshot, proposal=None):
    parsed = json.loads(strip_json_fences(output))
    if not isinstance(parsed, dict):
        raise ValueError("expected JSON object")
    if kind == "plan":
        assumptions = parsed.get("assumptions", [])
        if not isinstance(assumptions, list) or not all(
            isinstance(a, str) and a.strip() for a in assumptions
        ):
            raise ValueError("planning assumptions must be a list of strings")
        for key in ("why", "what"):
            if not isinstance(parsed.get(key), str) or not parsed[key]:
                raise ValueError(f"{key} required")
        for key in ("acceptance", "tasks", "test_instructions"):
            if not isinstance(parsed.get(key), list) or not parsed[key]:
                raise ValueError(f"{key} required")
        seen = set()
        for criterion in parsed["acceptance"]:
            if not isinstance(criterion, dict):
                raise ValueError(
                    "acceptance requires identified criteria with evidence bindings"
                )
            cid = criterion.get("id")
            if not isinstance(cid, str) or not cid or cid in seen:
                raise ValueError("acceptance IDs must be unique non-empty strings")
            seen.add(cid)
            if (
                not isinstance(criterion.get("description"), str)
                or not criterion["description"].strip()
            ):
                raise ValueError("acceptance description required")
            for key, allowed in (
                ("checks", snapshot["source"]["checks"]),
                ("manual_gates", snapshot["manual_acceptance"]),
            ):
                values = criterion.get(key)
                if values is None and key == "manual_gates" and not allowed:
                    values = []
                    criterion["manual_gates"] = values
                if not isinstance(values, list) or not all(
                    isinstance(v, str) and v in allowed for v in values
                ):
                    raise ValueError(
                        "acceptance must bind configured checks and manual gates"
                    )
            if not criterion["checks"] and not criterion["manual_gates"]:
                raise ValueError("acceptance criterion has no verification gate")
        for task in parsed["tasks"]:
            if not isinstance(task, dict):
                raise ValueError("task must be an object")
            if (
                not task.get("description")
                or not task.get("checks")
                or not set(task["checks"]).issubset(snapshot["source"]["checks"])
            ):
                raise ValueError("each task needs configured meaningful checks")
        blocking_questions = []
        for item in parsed.get("needs_input", []):
            if not all(
                key in item
                for key in ("question", "recommendation", "consequence", "blocking")
            ):
                raise ValueError(
                    "questions need recommendation, consequence and blocking status"
                )
            if item["blocking"]:
                blocking_questions.append(item)
        if blocking_questions:
            raise BlockingQuestionError(blocking_questions, parsed)
    else:
        if (
            type(parsed.get("passed")) is not bool
            or not isinstance(parsed.get("findings"), list)
            or not parsed.get("summary")
        ):
            raise ValueError("review needs passed, findings and summary")
    if kind == "review":
        for finding in parsed["findings"]:
            if isinstance(finding, str):
                continue
            if not isinstance(finding, dict) or finding.get("severity") not in {
                "blocking",
                "warning",
                "nit",
            }:
                raise ValueError("review findings need a valid severity")
            for key in ("rule_id", "file", "message", "evidence"):
                if not isinstance(finding.get(key), str):
                    raise ValueError(f"review finding {key} must be a string")
            if finding.get("line") is not None and type(finding["line"]) is not int:
                raise ValueError("review finding line must be an integer")
        if parsed["passed"] and any(
            isinstance(finding, dict) and finding.get("severity") == "blocking"
            for finding in parsed["findings"]
        ):
            raise ValueError("a review with blocking findings cannot pass")
        expected = {c["id"]: c for c in (proposal or {}).get("acceptance", [])}
        assessments = parsed.get("criteria")
        if not expected or not isinstance(assessments, list):
            raise ValueError("independent review must cover every approved criterion")
        seen = set()
        for assessment in assessments:
            if not isinstance(assessment, dict):
                raise ValueError("review criterion must be an object")
            cid = assessment.get("id")
            if cid not in expected or cid in seen:
                raise ValueError(
                    "review criterion IDs must match approved requirements exactly"
                )
            seen.add(cid)
            criterion = expected[cid]
            status = assessment.get("status")
            refs = assessment.get("evidence")
            required = {"check:" + name for name in criterion["checks"]}
            if (
                not isinstance(refs, list)
                or not all(isinstance(ref, str) and ref in required for ref in refs)
                or not required.issubset(refs)
            ):
                raise ValueError(
                    "review evidence must reference the criterion's canonical checks"
                )
            if status not in {"satisfied", "needs_manual", "unverified", "failed"}:
                raise ValueError("invalid criterion status")
            if status == "needs_manual" and not criterion["manual_gates"]:
                raise ValueError("manual deferral needs an approved manual gate")
            if parsed["passed"] and status in {"unverified", "failed"}:
                raise ValueError(
                    "successful review cannot leave approved criteria unverified"
                )
        if seen != set(expected):
            raise ValueError("independent review omitted approved criteria")
    return parsed
