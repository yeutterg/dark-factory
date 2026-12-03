"""Candidate-bound evidence, continuation views and human acceptance."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from dark_factory.adapters.git.local import pin
from dark_factory.continuation import describe
from dark_factory.control.base import ControllerCore, ControllerError, atomic, decided
from dark_factory.execution.policy import selected_route
from dark_factory.models import (
    TERMINAL_ROOT,
    sql_set,
)
from dark_factory.store import now_iso


def _latest(entries, key):
    return max(entries, key=lambda entry: str(entry.get(key) or ""), default=None)


EXTERNAL_KINDS = frozenset({"check", "status", "review"})


def assess_external(names, evidence, sha):
    """Judge each required outside check or reviewer on the exact candidate only.

    A name matches a check run, a commit status context or a reviewer login. Every
    kind that matches must pass: the latest check run concluded ``success``, the
    status is ``success``, or the reviewer's latest review of this commit is
    ``APPROVED``. Comments alone never pass.
    """
    results = []
    for requirement in names:
        found = []
        # "check:", "status:" and "review:" bind a requirement to one kind of
        # evidence. A bare name (older approved plans) matches every kind.
        kind, _, ident = requirement.partition(":")
        if kind in EXTERNAL_KINDS and ident:
            name = ident
        else:
            kind, name = "", requirement
        if evidence and evidence.get("head_sha") == sha:
            run = _latest(
                [
                    c
                    for c in evidence.get("checks", [])
                    if kind in {"", "check"} and c.get("name") == name
                ],
                "started_at",
            )
            if run:
                found.append(
                    {
                        "source": "check",
                        "passed": run.get("status") == "completed"
                        and run.get("conclusion") == "success",
                        "detail": run.get("conclusion") or run.get("status") or "",
                        "url": run.get("html_url", ""),
                    }
                )
            status = _latest(
                [
                    s
                    for s in evidence.get("statuses", [])
                    if kind in {"", "status"} and s.get("context") == name
                ],
                "updated_at",
            )
            if status:
                found.append(
                    {
                        "source": "status",
                        "passed": status.get("state") == "success",
                        "detail": status.get("state", ""),
                        "url": status.get("target_url") or "",
                    }
                )
            review = _latest(
                [
                    r
                    for r in evidence.get("reviews", [])
                    if kind in {"", "review"}
                    and str(r.get("author", "")).lower() == name.lower()
                    and r.get("commit_id") == sha
                    and r.get("state") in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED"}
                ],
                "submitted_at",
            )
            if review:
                found.append(
                    {
                        "source": "review",
                        "passed": review.get("state") == "APPROVED",
                        "detail": review.get("state", "").lower().replace("_", " "),
                        "url": review.get("url", ""),
                    }
                )
        results.append(
            {
                "name": requirement,
                "passed": bool(found) and all(f["passed"] for f in found),
                "observed": found,
            }
        )
    return results


def _reply_marker(comment, fallback_index):
    return str(
        comment.get("id") or f"{comment.get('createdAt') or ''}:{fallback_index}"
    )


def collect_unresolved_findings(evidence, sha, required_reviewers=None):
    """Extract normalized unresolved inline PR threads/comments bound to ``sha``."""
    if not evidence or evidence.get("head_sha") != sha:
        return []
    allowed_authors = None
    if required_reviewers:
        allowed_authors = {
            name.removeprefix("review:").lower() for name in required_reviewers
        }
    findings = []
    if "review_threads" in evidence:
        threads = evidence.get("review_threads") or []
        for thread in threads:
            if not isinstance(thread, dict) or thread.get("resolved"):
                continue
            comments = thread.get("comments") or []
            if not comments:
                continue
            first = comments[0]
            replies = comments[1:51]
            author = str((first.get("author") or {}).get("login") or "")
            if allowed_authors is not None and author.lower() not in allowed_authors:
                continue
            body = str(first.get("body") or "").strip()
            if not body:
                continue
            reviewer_markers = [
                _reply_marker(c, idx)
                for idx, c in enumerate(comments)
                if allowed_authors is None
                or str((c.get("author") or {}).get("login") or "").lower()
                in allowed_authors
            ]
            latest_reviewer_reply_id = (
                reviewer_markers[-1] if reviewer_markers else _reply_marker(first, 0)
            )
            findings.append(
                {
                    "thread_id": str(thread.get("thread_id") or ""),
                    "author": author,
                    "commit_id": ((first.get("commit") or {}).get("oid") or sha),
                    "path": str(thread.get("path") or ""),
                    "line": thread.get("line"),
                    "body": body[:8000],
                    "url": str(first.get("url") or ""),
                    "context": [
                        {
                            "author": str(
                                (reply.get("author") or {}).get("login") or ""
                            ),
                            "body": str(reply.get("body") or "")[:8000],
                            "created_at": reply.get("createdAt"),
                        }
                        for reply in replies
                    ],
                    "latest_reviewer_reply_id": latest_reviewer_reply_id,
                    "comment_count": len(comments),
                    "resolved": False,
                }
            )
        return findings
    for index, comment in enumerate(evidence.get("review_comments", []) or []):
        if not isinstance(comment, dict):
            continue
        if comment.get("resolved", False):
            continue
        commit_id = comment.get("commit_id")
        if commit_id and commit_id != sha:
            continue
        author = str(comment.get("author") or "")
        if allowed_authors is not None and author.lower() not in allowed_authors:
            continue
        body = str(comment.get("body") or "").strip()
        if not body:
            continue
        thread_id = str(
            comment.get("thread_id")
            or comment.get("id")
            or f"{comment.get('path', '')}:{comment.get('line', '')}:{index}"
        )
        findings.append(
            {
                "thread_id": thread_id,
                "author": author,
                "commit_id": commit_id or sha,
                "path": str(comment.get("path") or ""),
                "line": comment.get("line"),
                "body": body[:8000],
                "url": str(comment.get("url") or ""),
                "latest_reviewer_reply_id": str(comment.get("id") or thread_id),
                "comment_count": 1,
                "resolved": False,
            }
        )
    return findings


class ReviewMixin(ControllerCore):
    """Compute completion from candidate-bound facts and record acceptance."""

    def remediation_history(self, wid):
        rows = self.store.query(
            "SELECT * FROM remediation_passes WHERE root_id=? ORDER BY pass_number,created_at",
            (wid,),
        )
        return [
            {
                "id": row["id"],
                "pass_number": row["pass_number"],
                "candidate_sha": row["candidate_sha"],
                "new_sha": row["new_sha"],
                "attempt_id": row["attempt_id"],
                "status": row["status"],
                "failure": row["failure"],
                "findings": json.loads(row["findings_json"] or "[]"),
                "dispositions": json.loads(row["dispositions_json"] or "[]"),
                "created_at": row["created_at"],
                "completed_at": row["completed_at"],
            }
            for row in rows
        ]

    def _remediation_disposition_state(self, wid):
        """Latest succeeded disposition per thread across all SHAs for this root."""
        state = {}
        for row in self.store.query(
            "SELECT findings_json,dispositions_json FROM remediation_passes "
            "WHERE root_id=? AND status='succeeded' ORDER BY pass_number,created_at",
            (wid,),
        ):
            findings = {
                str(f.get("thread_id")): f
                for f in json.loads(row["findings_json"] or "[]")
                if isinstance(f, dict) and f.get("thread_id")
            }
            dispositions = json.loads(row["dispositions_json"] or "[]")
            if dispositions:
                for disp in dispositions:
                    if not isinstance(disp, dict) or not disp.get("thread_id"):
                        continue
                    tid = str(disp["thread_id"])
                    outcome = disp.get("disposition")
                    if outcome in {"applied", "declined", "needs_human"}:
                        finding = findings.get(tid, {})
                        state[tid] = {
                            "disposition": outcome,
                            "reply_id": finding.get("latest_reviewer_reply_id"),
                        }
            else:
                for tid, finding in findings.items():
                    state[tid] = {
                        "disposition": "applied",
                        "reply_id": finding.get("latest_reviewer_reply_id"),
                    }
        return state

    def _external(self, wid, row=None):
        """Outside reviews recorded for the current candidate, judged by code."""
        row = row or self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        snapshot = json.loads(row["snapshot_json"] or "{}")
        names = snapshot.get("external_acceptance", [])
        sha = (
            json.loads(row["candidate_commits"] or "{}")
            .get(row["repo"], {})
            .get("commit")
        )
        recorded = (
            self.store.one(
                "SELECT * FROM external_reviews WHERE root_id=? AND candidate=?",
                (wid, sha),
            )
            if sha
            else None
        )
        evidence = json.loads(recorded["payload_json"]) if recorded else None
        results = assess_external(names, evidence, sha)
        remediation_policy = snapshot.get("remediation") or self.cfg.remediation
        required_reviewers = remediation_policy.get("required_reviewers") or None
        raw_unresolved = collect_unresolved_findings(evidence, sha, required_reviewers)
        disp_state = self._remediation_disposition_state(wid)
        unresolved = []
        actionable = []
        for finding in raw_unresolved:
            tid = finding.get("thread_id")
            prev = disp_state.get(tid)
            reopened = bool(
                prev
                and prev.get("reply_id") is not None
                and finding.get("latest_reviewer_reply_id") != prev.get("reply_id")
            )
            if prev and not reopened:
                if prev["disposition"] in {"applied", "declined"}:
                    continue
                if prev["disposition"] == "needs_human":
                    unresolved.append({**finding, "disposition": "needs_human"})
                    continue
            unresolved.append(finding)
            actionable.append(finding)

        observed_reviewers = set()
        if evidence and evidence.get("head_sha") == sha:
            for review in evidence.get("reviews", []):
                if review.get("commit_id") == sha and review.get("author"):
                    observed_reviewers.add(str(review["author"]).lower())
            for thread in evidence.get("review_threads", []):
                for comment in thread.get("comments") or []:
                    commit_oid = (comment.get("commit") or {}).get("oid")
                    author = (comment.get("author") or {}).get("login")
                    if author and (not commit_oid or commit_oid == sha):
                        observed_reviewers.add(str(author).lower())
            for check in evidence.get("checks", []):
                if check.get("status") == "completed" and check.get("name"):
                    observed_reviewers.add(str(check["name"]).lower())
            for status in evidence.get("statuses", []):
                if status.get("state") in {
                    "success",
                    "failure",
                    "error",
                } and status.get("context"):
                    observed_reviewers.add(str(status["context"]).lower())

        outstanding_reviewers = [
            name
            for name in (required_reviewers or [])
            if name.removeprefix("review:").lower() not in observed_reviewers
        ]
        is_external_root = bool(
            self.store.one("SELECT 1 FROM external_work WHERE root_id=?", (wid,))
        )
        pr_created = bool(self._created_pr(wid, row["repo"]))
        remediation_active = bool(
            remediation_policy.get("enabled")
            and not row["origin"].startswith("improvement:")
            and is_external_root
            and (not snapshot.get("simulation") or recorded is not None or pr_created)
        )
        phase = "settled"
        if remediation_active and sha:
            passes_count = self.store.one(
                "SELECT COUNT(*) n FROM remediation_passes WHERE root_id=?", (wid,)
            )["n"]
            max_passes = remediation_policy.get("max_passes", 0)
            if self.store.get_op(f"remediation:cap:{wid}:{sha}", ""):
                phase = "capped"
            elif self.store.get_op(f"remediation:timeout:{wid}:{sha}", ""):
                phase = "timed_out"
            elif outstanding_reviewers:
                phase = "pending"
            elif actionable:
                phase = "capped" if passes_count >= max_passes else "pending"
            else:
                phase = "settled"
        if evidence and "review_comments" in evidence and evidence["review_comments"]:
            comments = evidence["review_comments"]
        elif evidence and evidence.get("review_threads"):
            comments = [
                {
                    "thread_id": thread.get("thread_id", ""),
                    "resolved": bool(thread.get("resolved")),
                    "author": (comment.get("author") or {}).get("login", ""),
                    "path": thread.get("path", ""),
                    "line": thread.get("line"),
                    "commit_id": (comment.get("commit") or {}).get("oid", ""),
                    "created_at": comment.get("createdAt", ""),
                    "body": comment.get("body", ""),
                    "url": comment.get("url", ""),
                }
                for thread in evidence.get("review_threads", [])
                for comment in (thread.get("comments") or [])
            ]
        else:
            comments = []
        return {
            "required": results,
            "remaining": [r["name"] for r in results if not r["passed"]],
            "pr": {
                "number": recorded["pr_number"],
                "url": recorded["url"],
                "read_at": recorded["at"],
                "read_by": recorded["actor"],
            }
            if recorded
            else None,
            "reviews": evidence.get("reviews", []) if evidence else [],
            "comments": comments,
            "unresolved_findings": unresolved,
            "actionable_findings": actionable,
            "review_phase": phase,
            "outstanding_reviewers": outstanding_reviewers,
        }

    def _packet(self, wid, error=None):
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        records = []
        for job in self.jobs(wid):
            for attempt in self.store.query(
                "SELECT * FROM attempts WHERE job_id=?", (job["id"],)
            ):
                records.append(
                    {
                        "kind": job["kind"],
                        "attempt": attempt["id"],
                        "status": attempt["status"],
                        "archive": attempt["archive_path"],
                        "workspace": attempt["workspace"]
                        if attempt["cleanup_status"] != "cleaned"
                        else None,
                        "cost_cents": attempt["cost_cents"],
                        "error": attempt["error"],
                        "cleanup": attempt["cleanup_status"],
                        "recovery_runtime": str(
                            self.cfg.state_dir / "runtime" / attempt["id"]
                        )
                        if attempt["cleanup_status"] == "archive_failed"
                        else None,
                    }
                )
        snapshot = json.loads(row["snapshot_json"])
        plan = json.loads(row["plan_json"])
        candidate_map = json.loads(row["candidate_commits"])
        candidate_sha = candidate_map.get(row["repo"], {}).get("commit")
        completed_gates = {
            gate["name"]
            for gate in self.store.query(
                "SELECT name FROM manual_gates WHERE root_id=? AND candidate=? AND passed=1",
                (wid, candidate_sha),
            )
        }
        for candidate in candidate_map.values():
            candidate["archive"] = str(self.store.resolve_path(candidate["archive"]))
            candidate["diff"] = str(Path(candidate["archive"]) / "diff.patch")
        external = self._external(wid, row)
        assumptions = list(plan.get("proposal", {}).get("assumptions", []))
        implementation_assumptions_recorded = False
        if candidate_sha:
            result_path = Path(candidate_map[row["repo"]]["archive"]) / "result.json"
            if result_path.is_file():
                implementation_result = json.loads(result_path.read_text())
                assumptions += implementation_result.get("assumptions", [])
                implementation_assumptions_recorded = implementation_result.get(
                    "assumptions_recorded", False
                )
        remediation_history = self.remediation_history(wid)
        failed_remediations = [
            entry for entry in remediation_history if entry["status"] == "failed"
        ]
        acceptance_raw = self.store.get_op(f"acceptance:{wid}", "")
        acceptance_record = json.loads(acceptance_raw) if acceptance_raw else None
        packet = {
            "kind": "result",
            "simulation": snapshot["simulation"],
            "ready_to_merge": False,
            "status": row["status"],
            "needs_input": plan.get("needs_input", []),
            "acceptance": acceptance_record,
            "exec_summary": {
                "outcome": row["status"],
                "changes": plan.get("proposal", {}).get("what", row["title"]),
                "assumptions": list(dict.fromkeys(assumptions)),
                "implementation_assumptions_recorded": implementation_assumptions_recorded,
                "repairs": [
                    dict(a)
                    for a in self.store.query(
                        "SELECT at,payload_json FROM audit WHERE action='repair.activate' AND json_extract(payload_json,'$.root')=? ORDER BY at,rowid",
                        (wid,),
                    )
                ],
                "candidate": candidate_map,
                "commits": candidate_map.get(row["repo"], {}).get("commits", []),
                "next_action": self.continuation(wid)["next_action"],
                "remaining_manual_steps": [
                    name
                    for name in snapshot["manual_acceptance"]
                    if name not in completed_gates
                ],
                "remaining_outside_reviews": external["remaining"],
                "remediation_review_phase": external["review_phase"],
                "outstanding_remediation_reviewers": external["outstanding_reviewers"],
                "open_remediation_findings": external["unresolved_findings"],
                "remediation_failed": bool(failed_remediations),
                "last_remediation_failure": failed_remediations[-1]["failure"]
                if failed_remediations
                else None,
            },
            "What changed": row["title"],
            "What to review": "Review the code diff, automated test results, and independent review.",
            "What to test": [
                {
                    "n": i + 1,
                    "setup": f"Use a separate checkout of candidate {candidate_sha}; execution profile: {self.cfg.execution.get('profile', 'native')}. See the verified implementation archive.",
                    "action": step,
                    "expected": plan.get("proposal", {}).get("acceptance", []),
                }
                for i, step in enumerate(
                    plan.get("proposal", {}).get("test_instructions", [])
                )
            ],
            "approved_plan": {
                "root": wid,
                "version": row["plan_version"],
                "digest": row["approved_digest"],
                "command": [
                    "dark-factory",
                    "--config",
                    str(self.cfg.source_path),
                    "proposal",
                    wid,
                    "--version",
                    str(row["plan_version"]),
                ],
            },
            "candidate": candidate_map,
            "acceptance_coverage": self.coverage(wid),
            "continuation": self.continuation(wid),
            "ready_for_human_review": self.continuation(wid)["next_action"]["kind"]
            == "human_review",
            "manual_attestations": [
                dict(gate)
                for gate in self.store.query(
                    "SELECT name,actor,at,candidate,passed,evidence FROM manual_gates WHERE root_id=? AND candidate=? ORDER BY name",
                    (wid, candidate_sha),
                )
            ],
            "attempts": records,
            "spent_cents": row["spent_cents"],
            "reserved_cents": row["reserved_cents"],
            "manual_remaining": [
                name
                for name in snapshot["manual_acceptance"]
                if name not in completed_gates
            ],
            "external_reviews": external,
            "external_remaining": external["remaining"],
            "remediation_history": remediation_history,
            "missing_evidence": [
                missing
                for criterion in self.coverage(wid)
                for missing in criterion["missing_evidence"]
            ]
            + [
                "manual:" + name
                for name in snapshot["manual_acceptance"]
                if name not in completed_gates
            ]
            + ["external:" + name for name in external["remaining"]],
            "error": error,
            "recommended_next_step": "Accepted and complete; review artifacts are saved."
            if row["status"] == "accepted"
            else "Review the changes and finish any manual checks; merging stays with you."
            if row["status"] == "awaiting_review"
            else f"Answer the planner's question to continue (dark-factory answer {wid} --message '...')."
            if row["status"] == "interrupted" and plan.get("needs_input")
            else f"Paused: resume with dark-factory continue-work {wid}, or stop and replan."
            if row["status"] == "interrupted"
            else "Check what failed, then replan to continue.",
        }
        self.store.execute(
            "UPDATE work_items SET packet_json=? WHERE id=?", (json.dumps(packet), wid)
        )
        return packet

    @decided
    def coverage(self, wid):
        """Compute completion from candidate-bound facts, never a model's overall verdict."""
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        candidate = json.loads(row["candidate_commits"])
        proposal = json.loads(row["plan_json"]).get("proposal", {})
        snapshot = json.loads(row["snapshot_json"])
        checks, assessments = set(), {}
        for job in self.jobs(wid):
            if job["kind"] not in {"check", "review"} or job["status"] != "succeeded":
                continue
            attempt = self.store.one(
                "SELECT * FROM attempts WHERE job_id=? AND status='succeeded'",
                (job["id"],),
            )
            if (
                not attempt
                or json.loads(attempt["inputs_json"])["candidate"] != candidate
            ):
                continue
            result = json.loads(attempt["result_json"])
            if job["kind"] == "check":
                sha = candidate.get(row["repo"], {}).get("commit")
                checks.update(
                    c["command"]
                    for c in result.get("checks", [])
                    if c.get("exit_code") == 0 and c.get("candidate") == sha
                )
            else:
                evidence = self.store.one(
                    "SELECT payload_json FROM evidence WHERE attempt_id=?",
                    (attempt["id"],),
                )
                if evidence:
                    try:
                        review = self._parse_role(
                            "review",
                            json.loads(evidence[0])["output"],
                            snapshot,
                            proposal,
                        )
                        if review["passed"]:
                            assessments = {c["id"]: c for c in review["criteria"]}
                    except (ValueError, KeyError, TypeError):
                        pass
        sha = candidate.get(row["repo"], {}).get("commit")
        manual = {
            g["name"]
            for g in self.store.query(
                "SELECT name FROM manual_gates WHERE root_id=? AND candidate=? AND passed=1",
                (wid, sha),
            )
        }
        coverage = []
        for criterion in proposal.get("acceptance", []):
            missing = ["check:" + c for c in criterion["checks"] if c not in checks]
            missing += [
                "manual:" + g for g in criterion["manual_gates"] if g not in manual
            ]
            if criterion["id"] not in assessments:
                missing.append("independent-review:" + criterion["id"])
            coverage.append(
                {
                    **criterion,
                    "status": "verified" if not missing else "incomplete",
                    "missing_evidence": missing,
                }
            )
        return coverage

    @decided
    def continuation(self, wid):

        row = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not row:
            raise ControllerError("work item not found")
        allowed, reason = self.dispatch_allowed()
        automated_work_pending = row["status"] in {"planning", "approved", "running"}
        if allowed or not automated_work_pending:
            reason = ""
        if row["snapshot_json"]:
            snapshot = json.loads(row["snapshot_json"])
            if row["approved_digest"] and not self._approval_current(row):
                reason = "approved inputs changed; a revised proposal is required"
            elif automated_work_pending and datetime.fromisoformat(
                snapshot["deadline"]
            ) <= datetime.now(UTC):
                reason = "root deadline expired"
            elif automated_work_pending and (
                row["spent_cents"] + row["reserved_cents"]
                >= row["spending_ceiling_cents"]
            ):
                reason = "root allowance exhausted"
        if not reason and row["status"] in {"approved", "running"}:
            succeeded = {
                j["logical_id"] for j in self.jobs(wid) if j["status"] == "succeeded"
            }
            eligible = [
                j
                for j in self.required_jobs(wid)
                if j["status"] == "ready"
                and set(json.loads(j["depends_on"])) <= succeeded
            ]
            if eligible:
                blockers = []
                for j in eligible:
                    spec = json.loads(j["spec_json"])
                    route = (
                        selected_route(
                            self.cfg,
                            spec["role"],
                            snapshot.get("effective_routes"),
                        )
                        if spec.get("role")
                        else None
                    )
                    blockers.append(self._budget_blocker(row, j, spec, route))
                if all(blockers):
                    reason = blockers[0]
        view = describe(
            row,
            self.required_jobs(wid),
            self.coverage(wid) if row["snapshot_json"] else [],
            reason if (reason or not allowed) else "",
        )
        if reason and row["status"] == "awaiting_review":
            view["next_action"] = {
                "kind": "blocked",
                "reason": reason,
                "next_step": "Revalidate the exact candidate and approved authority.",
            }
        return view

    @atomic
    def reconcile_continuations(self):
        """Repair dropped status handoffs, never create new work or retry failed attempts."""
        # A finished root's view cannot change once it has been persisted at that status.
        for row in self.store.query(
            f"""SELECT w.* FROM work_items w LEFT JOIN ops o ON o.key='continuation:'||w.id
            WHERE w.status NOT IN {sql_set(TERMINAL_ROOT)}
            OR o.value IS NULL OR json_extract(o.value,'$.root_status') IS NOT w.status
            OR EXISTS (SELECT 1 FROM jobs j WHERE j.work_item_id=w.id
                       AND j.status IN ('leased','running','cancelling'))
            ORDER BY w.created_at,w.rowid"""
        ):
            if row["status"] in {"approved", "running"} and self._approval_current(row):
                jobs = self.jobs(row["id"])
                succeeded = {
                    j["logical_id"] for j in jobs if j["status"] == "succeeded"
                }
                for job in jobs:
                    if (
                        job["status"] == "blocked"
                        and set(json.loads(job["depends_on"])) <= succeeded
                    ):
                        self.store.execute(
                            "UPDATE jobs SET status='ready' WHERE id=?", (job["id"],)
                        )
                        self.store.audit(
                            "controller",
                            "continuation.reconcile",
                            {"root": row["id"], "job": job["id"]},
                        )
            view = {**self.continuation(row["id"]), "root_status": row["status"]}
            value = json.dumps(view, sort_keys=True)
            key = "continuation:" + row["id"]
            if self.store.get_op(key, "") != value:
                self.store.set_op(key, value, "controller")

    @atomic
    def record_manual_gate(self, wid, name, candidate, actor, evidence, passed=True):
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not row or row["status"] != "awaiting_review":
            raise ControllerError("work item is not awaiting review")
        snapshot = json.loads(row["snapshot_json"])
        commits = json.loads(row["candidate_commits"])
        if (
            name not in snapshot["manual_acceptance"]
            or candidate != commits[row["repo"]]["commit"]
        ):
            raise ControllerError("manual gate or candidate mismatch")
        self._require_human(actor, row)
        if (
            not isinstance(evidence, str)
            or not evidence.strip()
            or type(passed) is not bool
        ):
            raise ControllerError("evidence and a boolean decision required")
        self.store.execute(
            "INSERT OR REPLACE INTO manual_gates(root_id,candidate,name,actor,at,passed,evidence) VALUES (?,?,?,?,?,?,?)",
            (wid, candidate, name, actor, now_iso(), int(passed), evidence),
        )
        self.store.audit(
            actor,
            "manual_gate",
            {"root": wid, "candidate": candidate, "name": name, "passed": passed},
        )
        self._packet(wid)
        self.reconcile_continuations()

    @atomic
    def accept(self, work_item_id, actor, allow_pending_reviews=True):

        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row or row["status"] != "awaiting_review":
            raise ControllerError("work item is not awaiting review")
        self._require_root_scope(row)
        if not self._approval_current(row):
            raise ControllerError("approved inputs changed; cannot accept")
        if any(j["status"] != "succeeded" for j in self.required_jobs(work_item_id)):
            raise ControllerError("required jobs have not succeeded")
        candidate = json.loads(row["candidate_commits"])[row["repo"]]
        snapshot = json.loads(row["snapshot_json"])
        if not snapshot["simulation"]:
            current = pin(
                Path(snapshot["source"]["path"]), snapshot["source"]["revision"]
            )
            if current not in {snapshot["base"], candidate["commit"]}:
                raise ControllerError(
                    "source target changed; revalidate against the new target before acceptance"
                )
        self.verify_candidate(row)
        for job in self.required_jobs(work_item_id):
            att = self.store.one(
                "SELECT * FROM attempts WHERE job_id=? AND status='succeeded'",
                (job["id"],),
            )
            self._verified_archive(att["id"], att["archive_path"])
            inputs = json.loads(att["inputs_json"])
            if job["kind"] in {"check", "review"} and inputs["candidate"] != json.loads(
                row["candidate_commits"]
            ):
                raise ControllerError("candidate evidence is stale")
        for name in json.loads(row["snapshot_json"])["manual_acceptance"]:
            gate = self.store.one(
                "SELECT passed FROM manual_gates WHERE root_id=? AND candidate=? AND name=?",
                (work_item_id, candidate["commit"], name),
            )
            if not gate or not gate["passed"]:
                raise ControllerError(f"manual gate missing: {name}")
        external = self._external(work_item_id, row)
        remaining = external["remaining"]
        if remaining:
            raise ControllerError(
                "outside review missing on this candidate: " + ", ".join(remaining)
            )
        coverage = self.coverage(work_item_id)
        if not coverage or any(c["status"] != "verified" for c in coverage):
            raise ControllerError("approved acceptance criteria remain incomplete")
        if snapshot["source"].get("require_live_evidence") and snapshot["simulation"]:
            raise ControllerError(
                "live evidence required; simulation cannot qualify this outcome"
            )
        tasks = self.tasks_view(work_item_id)["tasks"]
        waiting = [
            t for t in tasks if t["owner_kind"] == "agent" and t["state"] == "inbox"
        ]
        if waiting:
            raise ControllerError(
                "an agent request is still waiting for admission and would be "
                "lost; reject with feedback to replan it: "
                + ", ".join(t["title"] for t in waiting[:5])
            )
        unfinished_tasks = [
            task for task in tasks if task["required"] and task["state"] != "done"
        ]
        if unfinished_tasks:
            raise ControllerError(
                "required tasks remain incomplete: "
                + ", ".join(task["title"] for task in unfinished_tasks[:5])
            )
        self._require_human(actor, row)
        if external["review_phase"] == "pending" and not allow_pending_reviews:
            details = []
            if external["outstanding_reviewers"]:
                details.append(
                    "outstanding reviewers: "
                    + ", ".join(external["outstanding_reviewers"])
                )
            if external["unresolved_findings"]:
                details.append(f"open findings: {len(external['unresolved_findings'])}")
            raise ControllerError(
                "external review wait is still pending"
                + (f" ({'; '.join(details)})" if details else "")
                + "; pass --allow-pending-reviews to accept early"
            )
        accepted_at = now_iso()
        acceptance_context = {
            "work_item_id": work_item_id,
            "actor": actor,
            "at": accepted_at,
            "candidate": candidate["commit"],
            "review_phase": external["review_phase"],
            "early": external["review_phase"] == "pending",
            "outstanding_reviewers": external["outstanding_reviewers"],
            "open_findings": external["unresolved_findings"],
        }
        self.store.set_op(
            f"acceptance:{work_item_id}", json.dumps(acceptance_context), actor
        )
        self.store.execute(
            "UPDATE work_items SET status='accepted',presentation_stage='Done',accepted_at=? WHERE id=?",
            (accepted_at, work_item_id),
        )
        self.store.audit(actor, "accept", acceptance_context)
        self._packet(work_item_id)

    def review_packet(self, wid):
        row = self.store.one("SELECT packet_json FROM work_items WHERE id=?", (wid,))
        if not row:
            raise ControllerError("work item not found")
        return json.loads(row["packet_json"] or "{}")

    @decided
    def status(self):
        from dark_factory.improvement import stored_improvements

        allowed, reason = self.dispatch_allowed()
        return {
            "project": self.cfg.project_name,
            "dispatch": {
                "allowed": allowed,
                "reason": reason,
                "pause": self.store.get_op("pause"),
                "drain": self.store.get_op("drain"),
                "subprocess_backend": self.active_subprocess_backend(),
            },
            "work_items": [
                dict(r)
                for r in self.store.query(
                    "SELECT id,title,status,presentation_stage,spent_cents,reserved_cents FROM work_items"
                )
            ],
            "jobs": [
                dict(r)
                for r in self.store.query(
                    "SELECT id,work_item_id,kind,status FROM jobs"
                )
            ],
            "continuations": [
                self.continuation(r["id"])
                for r in self.store.query("SELECT id FROM work_items")
            ],
            "improvements": stored_improvements(self.store, self.cfg),
            "improvement_loop": self.improvement_status(),
            "quality_observer": self.quality_status(),
        }
