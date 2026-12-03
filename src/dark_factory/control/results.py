"""Attempt settlement: evidence checks, costs and bounded repair."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from dark_factory import artifacts
from dark_factory.control.base import ControllerCore, ControllerError, atomic
from dark_factory.control.roles import BlockingQuestionError, parse_role
from dark_factory.models import ACTIVE_ATTEMPT
from dark_factory.resume_policy import is_interruption
from dark_factory.store import new_id, now_iso


class ResultsMixin(ControllerCore):
    """Settle attempt results and activate the preapproved repair branch."""

    def _fail_root(self, wid, error):
        self.store.execute(
            "UPDATE work_items SET status='failed',presentation_stage='Review' WHERE id=?",
            (wid,),
        )
        self._packet(wid, error)

    def _fail_remediation_pass(self, wid, pass_id, reason, failed_job_id=None):
        """Restore the prior acceptable candidate and flag the failed remediation pass."""
        remediation_pass = self.store.one(
            "SELECT * FROM remediation_passes WHERE id=?",
            (pass_id,),
        )
        if not remediation_pass:
            self._fail_root(wid, reason)
            return
        self.store.execute(
            "UPDATE work_items SET candidate_commits=?,status='awaiting_review',presentation_stage='Review' WHERE id=?",
            (remediation_pass["prior_candidate_json"], wid),
        )
        for prior_job_id, prior_status in json.loads(
            remediation_pass["prior_jobs_json"] or "{}"
        ).items():
            self.store.execute(
                "UPDATE jobs SET status=? WHERE id=?",
                (prior_status, prior_job_id),
            )
        for pass_job in self.jobs(wid):
            if (
                json.loads(pass_job["spec_json"]).get("remediation_pass_id") == pass_id
                and pass_job["id"] != failed_job_id
                and pass_job["status"] in {"blocked", "ready", "interrupted"}
            ):
                self.store.execute(
                    "UPDATE jobs SET status='not_needed' WHERE id=?",
                    (pass_job["id"],),
                )
        self.store.execute(
            "UPDATE remediation_passes SET status='failed',failure=?,completed_at=? WHERE id=?",
            (
                (reason or "remediation failed")[:1000],
                now_iso(),
                pass_id,
            ),
        )
        self.store.audit(
            "controller",
            "remediation.failed",
            {
                "root": wid,
                "pass_id": pass_id,
                "reason": (reason or "remediation failed")[:500],
            },
        )
        self._packet(wid)

    @atomic
    def finish_attempt(
        self,
        attempt_id,
        ok,
        output,
        cost_cents,
        archive_path,
        error=None,
        timed_out=False,
        cancelled=False,
    ):

        attempt = self.store.one("SELECT * FROM attempts WHERE id=?", (attempt_id,))
        if not attempt:
            raise ControllerError("attempt not found")
        if attempt["status"] not in ACTIVE_ATTEMPT:
            raise ControllerError(
                "attempt is no longer active; late or duplicate result rejected"
            )
        if type(cost_cents) is not int or cost_cents < 0:
            raise ControllerError("cost must be a non-negative integer")
        job = self.store.one("SELECT * FROM jobs WHERE id=?", (attempt["job_id"],))
        root = self.store.one(
            "SELECT * FROM work_items WHERE id=?", (job["work_item_id"],)
        )
        try:
            self._policy(root["repo"])
        except Exception as exc:
            # An active attempt must always be settleable, even when the
            # approved inputs cannot be evaluated right now.
            return self._settle_policy_unavailable(attempt, job, root, cost_cents, exc)
        snapshot = json.loads(root["snapshot_json"])
        result = {}
        archive_digest = None
        # Failures decided by approval, budget, scope or integrity are never resumed.
        settled_by_policy = False
        if archive_path:
            expected = self.cfg.state_dir / "archives" / attempt_id
            try:
                if Path(archive_path).resolve() != expected.resolve():
                    raise ValueError("unexpected archive path")
                manifest = artifacts.verify(expected)
                if (
                    manifest["attempt_id"] != attempt_id
                    or manifest["job_id"] != job["id"]
                ):
                    raise ValueError("archive identity mismatch")
                result = json.loads((expected / "result.json").read_text())
                if result["inputs"] != json.loads(attempt["inputs_json"]):
                    raise ValueError("evidence inputs mismatch")
                if result.get("output") != output:
                    raise ValueError("output differs from archived evidence")
                archive_digest = artifacts.digest(expected / "manifest.json")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                ok = False
                error = f"invalid durable archive: {exc}"
                settled_by_policy = True
        elif ok:
            ok = False
            error = "missing durable archive"
        timed_out = (
            timed_out
            or datetime.fromisoformat(attempt["deadline"]) <= datetime.now(UTC)
            or (
                job["lease_until"]
                and datetime.fromisoformat(job["lease_until"]) <= datetime.now(UTC)
            )
        )
        # Only the controller's own record decides an operator cancel. A worker
        # that stopped because its deadline passed reports that as a time limit.
        cancelled = attempt["status"] == "cancelling" or root["status"] == "cancelled"
        ok = bool(ok and not timed_out and not cancelled and result.get("ok", False))
        if job["kind"] not in {"plan", "critique"} and not self._approval_current(root):
            ok = False
            error = "approved inputs changed during attempt"
            settled_by_policy = True
        parsed = None
        if ok and job["kind"] in {"plan", "critique", "review"}:
            try:
                parsed = self._parse_role(
                    job["kind"],
                    output,
                    snapshot,
                    json.loads(root["plan_json"]).get("proposal", {}),
                )
                if job["kind"] != "plan" and not parsed["passed"]:
                    ok = False
                    error = "blocking independent findings: " + json.dumps(
                        parsed["findings"]
                    )
            except BlockingQuestionError as exc:
                ok = False
                error = str(exc)
                plan_doc = json.loads(root["plan_json"] or "{}")
                plan_doc["needs_input"] = exc.questions
                packet = json.loads(root["packet_json"] or root["plan_json"] or "{}")
                packet["needs_input"] = exc.questions
                self.store.execute(
                    "UPDATE work_items SET plan_json=?,packet_json=? WHERE id=?",
                    (json.dumps(plan_doc), json.dumps(packet), root["id"]),
                )
            except (ValueError, KeyError, TypeError) as exc:
                ok = False
                error = f"invalid role result: {exc}"
        if cost_cents > json.loads(job["spec_json"])["budget_cents"]:
            ok = False
            error = "attempt spending exceeded reserved limit"
            settled_by_policy = True
        if ok and job["kind"] == "implement":
            candidate = result.get("candidate", {})
            if not candidate.get("commit") or candidate.get("scope_violations"):
                ok = False
                error = "candidate missing or changed protected/out-of-scope paths"
                settled_by_policy = True
            else:
                self.store.execute(
                    "UPDATE work_items SET candidate_commits=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                root["repo"]: {
                                    "commit": candidate["commit"],
                                    "base": candidate["base"],
                                    "archive": archive_path,
                                    "diff_sha256": candidate["diff_sha256"],
                                    **(
                                        {"commits": candidate["commits"]}
                                        if candidate.get("commits")
                                        else {}
                                    ),
                                }
                            }
                        ),
                        root["id"],
                    ),
                )
        elif ok and job["kind"] == "remediate" and not result.get("no_changes"):
            candidate = result.get("candidate", {})
            if not candidate.get("commit") or candidate.get("scope_violations"):
                ok = False
                error = "candidate missing or changed protected/out-of-scope paths"
                settled_by_policy = True
            else:
                self.store.execute(
                    "UPDATE work_items SET candidate_commits=? WHERE id=?",
                    (
                        json.dumps(
                            {
                                root["repo"]: {
                                    "commit": candidate["commit"],
                                    "base": candidate["base"],
                                    "archive": archive_path,
                                    "diff_sha256": candidate["diff_sha256"],
                                    **(
                                        {"commits": candidate["commits"]}
                                        if candidate.get("commits")
                                        else {}
                                    ),
                                }
                            }
                        ),
                        root["id"],
                    ),
                )
        if job["kind"] == "check":
            metrics = {}
            for stage in result.get("stages", []):
                for name, value in stage.get("metrics", {}).items():
                    if not isinstance(name, str) or type(value) not in {int, float}:
                        ok = False
                        error = "metrics.json must be a numeric map"
                        continue
                    metrics[(stage.get("stage", "check"), name)] = float(value)
            candidate_info = json.loads(root["candidate_commits"] or "{}").get(
                root["repo"], {}
            )
            commit = candidate_info.get("commit")
            budgets = (snapshot.get("pipeline") or {}).get("budgets", {})
            violations = []
            if commit:
                for (stage_name, name), value in metrics.items():
                    baseline = self.store.one(
                        """SELECT value FROM commit_metrics WHERE repo=? AND commit_sha=?
                        AND name=? ORDER BY recorded_at DESC LIMIT 1""",
                        (root["repo"], snapshot["base"], name),
                    )
                    limits = budgets.get(name, {})
                    if "max" in limits and value > limits["max"]:
                        violations.append(f"{name} {value:g} exceeds {limits['max']:g}")
                    if (
                        "max_delta" in limits
                        and baseline
                        and value - baseline["value"] > limits["max_delta"]
                    ):
                        violations.append(
                            f"{name} delta {value - baseline['value']:g} exceeds {limits['max_delta']:g}"
                        )
                    self.store.execute(
                        """INSERT OR REPLACE INTO commit_metrics
                        (repo,commit_sha,stage,name,value,attempt_id,recorded_at)
                        VALUES (?,?,?,?,?,?,?)""",
                        (
                            root["repo"],
                            commit,
                            stage_name,
                            name,
                            value,
                            attempt_id,
                            now_iso(),
                        ),
                    )
            if violations:
                ok = False
                error = "metric budget failed: " + "; ".join(violations)
                result["failure_kind"] = "metric-budget"
                result["metric_violations"] = violations
        status = (
            "cancelled"
            if cancelled
            else "timed_out"
            if timed_out
            else "succeeded"
            if ok
            else "failed"
        )
        self.store.execute(
            "UPDATE attempts SET status=?,ended_at=?,cost_cents=?,error=?,archive_path=COALESCE(?,archive_path),result_json=? WHERE id=?",
            (
                status,
                now_iso(),
                cost_cents,
                error,
                archive_path,
                json.dumps(result),
                attempt_id,
            ),
        )
        self.store.execute(
            "UPDATE jobs SET status=?,worker_id=NULL,lease_until=NULL WHERE id=?",
            (status, job["id"]),
        )
        reservation = json.loads(job["spec_json"])["budget_cents"]
        self.store.execute(
            "UPDATE work_items SET reserved_cents=MAX(reserved_cents-?,0),spent_cents=spent_cents+? WHERE id=?",
            (reservation, cost_cents, root["id"]),
        )
        route = json.loads(attempt["inputs_json"]).get("route")
        self.store.execute(
            "INSERT INTO costs(id,root_id,attempt_id,source,amount_cents,currency,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                new_id("cost"),
                root["id"],
                attempt_id,
                route["billing_account"] if route else "local-check",
                cost_cents,
                "USD",
                "estimated"
                if snapshot["simulation"]
                else result.get("cost_status", "reported" if not route else "unknown"),
                now_iso(),
            ),
        )
        self.store.execute(
            "INSERT INTO evidence(id,attempt_id,kind,path,digest,payload_json,inputs_json) VALUES (?,?,?,?,?,?,?)",
            (
                new_id("ev"),
                attempt_id,
                job["kind"],
                archive_path,
                archive_digest,
                json.dumps({"ok": ok, "output": output, "error": error}),
                attempt["inputs_json"],
            ),
        )
        self.store.execute(
            """UPDATE workers SET busy=CASE WHEN EXISTS(
            SELECT 1 FROM attempts WHERE worker_id=?
            AND status IN ('leased','running','cancelling')) THEN 1 ELSE 0 END
            WHERE id=?""",
            (attempt["worker_id"], attempt["worker_id"]),
        )
        if job["kind"] == "remediate":
            pass_id = json.loads(job["spec_json"]).get("remediation_pass_id")
            if pass_id and ok:
                new_sha = result.get("candidate", {}).get("commit")
                pass_status = "succeeded" if result.get("no_changes") else "verifying"
                self.store.execute(
                    "UPDATE remediation_passes SET status=?,new_sha=?,attempt_id=?,dispositions_json=?,completed_at=? WHERE id=?",
                    (
                        pass_status,
                        new_sha,
                        attempt_id,
                        json.dumps(result.get("dispositions", [])),
                        now_iso() if result.get("no_changes") else None,
                        pass_id,
                    ),
                )
            elif pass_id:
                self.store.execute(
                    "UPDATE remediation_passes SET attempt_id=? WHERE id=?",
                    (attempt_id, pass_id),
                )
            if ok and result.get("no_changes"):
                for follow in self.jobs(root["id"]):
                    if (
                        follow["status"] in {"blocked", "ready"}
                        and json.loads(follow["spec_json"]).get("remediation_pass_id")
                        == pass_id
                    ):
                        self.store.execute(
                            "UPDATE jobs SET status='not_needed' WHERE id=?",
                            (follow["id"],),
                        )
                self.store.execute(
                    "UPDATE work_items SET status='awaiting_review',presentation_stage='Review' WHERE id=?",
                    (root["id"],),
                )
                self._packet(root["id"])
        if ok and job["kind"] == "plan":
            packet = json.loads(root["plan_json"])
            packet["proposal"] = parsed
            self.store.execute(
                "UPDATE work_items SET plan_json=?,packet_json=? WHERE id=?",
                (json.dumps(packet), json.dumps(packet), root["id"]),
            )
            self.seed_plan_tasks(root["id"], parsed)
        elif ok and job["kind"] == "critique":
            packet = json.loads(root["plan_json"])
            packet["critique"] = parsed
            self.store.execute(
                "UPDATE work_items SET critique_json=?,packet_json=?,status='awaiting_approval',presentation_stage='Plan' WHERE id=?",
                (json.dumps(parsed), json.dumps(packet), root["id"]),
            )
        elif ok and job["kind"] == "review":
            remediation_pass_id = json.loads(job["spec_json"]).get(
                "remediation_pass_id"
            )
            if remediation_pass_id:
                self.store.execute(
                    "UPDATE remediation_passes SET status='succeeded',completed_at=? WHERE id=?",
                    (now_iso(), remediation_pass_id),
                )
                for prior in self.jobs(root["id"]):
                    prior_pass = json.loads(prior["spec_json"]).get(
                        "remediation_pass_id"
                    )
                    if (
                        prior["kind"] in {"check", "review"}
                        and prior["status"] == "succeeded"
                        and prior_pass != remediation_pass_id
                    ):
                        self.store.execute(
                            "UPDATE jobs SET status='superseded_by_remediation' WHERE id=?",
                            (prior["id"],),
                        )
            for optional in self.jobs(root["id"]):
                if optional["status"] == "standby":
                    self.store.execute(
                        "UPDATE jobs SET status='not_needed' WHERE id=?",
                        (optional["id"],),
                    )
            self.store.execute(
                "UPDATE work_items SET status='awaiting_review',presentation_stage='Review' WHERE id=?",
                (root["id"],),
            )
            self._packet(root["id"])
        elif not ok:
            remediation_pass_id = json.loads(job["spec_json"]).get(
                "remediation_pass_id"
            )
            reason = error or output or status
            cause = error or ""
            if remediation_pass_id:
                if cancelled:
                    for pass_job in self.jobs(root["id"]):
                        if (
                            json.loads(pass_job["spec_json"]).get("remediation_pass_id")
                            == remediation_pass_id
                            and pass_job["id"] != job["id"]
                            and pass_job["status"] in {"blocked", "ready"}
                        ):
                            self.store.execute(
                                "UPDATE jobs SET status='not_needed' WHERE id=?",
                                (pass_job["id"],),
                            )
                    self.store.execute(
                        "UPDATE remediation_passes SET status='cancelled',failure=?,completed_at=? WHERE id=?",
                        (
                            (reason or "cancelled")[:1000],
                            now_iso(),
                            remediation_pass_id,
                        ),
                    )
                    self.store.execute(
                        "UPDATE work_items SET status='cancelled' WHERE id=?",
                        (root["id"],),
                    )
                    self._packet(root["id"], reason)
                elif not settled_by_policy and is_interruption(
                    cause, timed_out, result.get("failure_kind")
                ):
                    self._record_interruption(root, job, attempt_id, cause, timed_out)
                else:
                    self._fail_remediation_pass(
                        root["id"], remediation_pass_id, reason, failed_job_id=job["id"]
                    )
            else:
                correctness_failure = (
                    archive_digest
                    and not timed_out
                    and not cancelled
                    and cost_cents <= json.loads(job["spec_json"])["budget_cents"]
                    and self._approval_current(root)
                    and (
                        job["kind"] == "check"
                        and self._checks_authorize_repair(root, snapshot, result)
                        or job["kind"] == "review"
                        and parsed is not None
                        and not parsed["passed"]
                        and parsed["findings"]
                    )
                )
                # Classification reads only the controller's or harness's own error,
                # never the agent's answer.
                intervened = bool(self.store.get_op(f"intervene:{attempt_id}", ""))
                if intervened and not ok:
                    cause = "operator intervention: checkpointed for operator guidance"
                critique_revision_eligible = bool(
                    self.cfg.max_plan_revisions > 0
                    and archive_digest
                    and not timed_out
                    and not cancelled
                    and cost_cents <= json.loads(job["spec_json"])["budget_cents"]
                    and job["kind"] == "critique"
                    and parsed is not None
                    and not parsed["passed"]
                    and parsed["findings"]
                    and root["plan_version"] <= self.cfg.max_plan_revisions
                    and (root["spent_cents"] + cost_cents)
                    < self.cfg.budgets["planning_cents"]
                    and not self.store.one(
                        "SELECT 1 FROM external_work WHERE root_id=? AND proposal_json IS NOT NULL",
                        (root["id"],),
                    )
                )
                if correctness_failure:
                    if not self._activate_repair(root["id"], job, attempt_id):
                        self._fail_root(root["id"], reason)
                elif cancelled:
                    self.store.execute(
                        "UPDATE work_items SET status='cancelled',presentation_stage='Review' WHERE id=?",
                        (root["id"],),
                    )
                    self._packet(root["id"], reason)
                elif not settled_by_policy and is_interruption(
                    cause, timed_out, result.get("failure_kind")
                ):
                    # Not judged, just stopped: continue or ask instead of failing the work.
                    self._record_interruption(root, job, attempt_id, cause, timed_out)
                else:
                    self._fail_root(root["id"], reason)
                    if critique_revision_eligible:
                        try:
                            self.start_planning(root["id"], "controller")
                            self.store.audit(
                                "controller",
                                "plan.auto_revise",
                                {
                                    "work_item_id": root["id"],
                                    "from_version": root["plan_version"],
                                    "attempt_id": attempt_id,
                                    "findings": parsed["findings"],
                                },
                            )
                        except ControllerError:
                            pass
        if not ok:
            # Unbind unresolved task instructions from the ended attempt so resumed
            # attempts receive them and accept() is never permanently blocked.
            self.store.execute(
                "UPDATE task_instructions SET attempt_id=NULL,"
                "state=CASE WHEN state='delivered' THEN 'queued' ELSE state END "
                "WHERE attempt_id=? AND state<>'resolved'",
                (attempt_id,),
            )
        self.store.execute("DELETE FROM ops WHERE key=?", (f"intervene:{attempt_id}",))
        self.store.audit(
            attempt["worker_id"],
            "attempt.finish",
            {"attempt_id": attempt_id, "status": status, "archive": archive_path},
        )
        self.reconcile_continuations()
        if self.store.one(
            "SELECT id FROM tasks WHERE root_id=? LIMIT 1", (root["id"],)
        ):
            self._refresh_task_document(root["id"], "controller")

    def _verified_archive(self, attempt_id, archive_path):
        """An archive is trusted only if it matches the digest recorded at settlement.

        Self-consistency alone is not enough: a replaced archive with a
        regenerated manifest would verify against itself.
        """
        path = self.store.resolve_path(archive_path)
        artifacts.verify(path)
        recorded = self.store.one(
            "SELECT digest FROM evidence WHERE attempt_id=?", (attempt_id,)
        )
        if recorded and recorded["digest"]:
            if artifacts.digest(path / "manifest.json") != recorded["digest"]:
                raise ControllerError(
                    "archive manifest differs from the digest recorded at settlement"
                )
        return path

    def verify_candidate(self, root):
        """The candidate's archive and diff match what was recorded for it."""
        candidate = json.loads(root["candidate_commits"]).get(root["repo"])
        if not candidate:
            return
        attempt = self.store.one(
            "SELECT id FROM attempts WHERE archive_path=? ORDER BY started_at DESC LIMIT 1",
            (candidate["archive"],),
        )
        if not attempt:
            raise ControllerError("candidate archive has no recorded attempt")
        path = self._verified_archive(attempt["id"], candidate["archive"])
        diff = (path / "diff.patch").read_bytes()
        if hashlib.sha256(diff).hexdigest() != candidate["diff_sha256"]:
            raise ControllerError("candidate diff differs from the recorded digest")

    def _settle_policy_unavailable(self, attempt, job, root, cost_cents, exc):
        """Minimal settlement that needs no policy: fail the step and the root."""
        from dark_factory.models import sql_set

        reason = f"policy_unavailable: {str(exc)[:300]}"
        self.store.execute(
            "UPDATE attempts SET status='failed',ended_at=?,cost_cents=?,error=? WHERE id=?",
            (now_iso(), cost_cents, reason, attempt["id"]),
        )
        self.store.execute(
            "UPDATE jobs SET status='failed',worker_id=NULL,lease_until=NULL WHERE id=?",
            (job["id"],),
        )
        self.store.execute(
            "UPDATE task_instructions SET attempt_id=NULL,"
            "state=CASE WHEN state='delivered' THEN 'queued' ELSE state END "
            "WHERE attempt_id=? AND state<>'resolved'",
            (attempt["id"],),
        )
        self.store.execute(
            "DELETE FROM ops WHERE key=?", (f"intervene:{attempt['id']}",)
        )
        spec = json.loads(job["spec_json"])
        reservation = spec["budget_cents"]
        remediation_pass_id = spec.get("remediation_pass_id")
        if remediation_pass_id:
            self.store.execute(
                "UPDATE work_items SET reserved_cents=MAX(reserved_cents-?,0),"
                "spent_cents=spent_cents+? WHERE id=?",
                (reservation, cost_cents, root["id"]),
            )
            self._fail_remediation_pass(
                root["id"], remediation_pass_id, reason, failed_job_id=job["id"]
            )
        else:
            self.store.execute(
                "UPDATE work_items SET reserved_cents=MAX(reserved_cents-?,0),"
                "spent_cents=spent_cents+?,status='failed',presentation_stage='Review' WHERE id=?",
                (reservation, cost_cents, root["id"]),
            )
        route = json.loads(attempt["inputs_json"] or "{}").get("route")
        self.store.execute(
            "INSERT INTO costs(id,root_id,attempt_id,source,amount_cents,currency,status,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                new_id("cost"),
                root["id"],
                attempt["id"],
                route["billing_account"] if route else "local-check",
                cost_cents,
                "USD",
                "unknown",
                now_iso(),
            ),
        )
        still_busy = (
            1
            if self.store.one(
                f"SELECT 1 FROM attempts WHERE worker_id=? AND status IN {sql_set(ACTIVE_ATTEMPT)} LIMIT 1",
                (attempt["worker_id"],),
            )
            else 0
        )
        self.store.execute(
            "UPDATE workers SET busy=? WHERE id=?", (still_busy, attempt["worker_id"])
        )
        self.store.audit(
            attempt["worker_id"],
            "attempt.finish",
            {"attempt_id": attempt["id"], "status": "failed", "error": reason},
        )

    def _checks_authorize_repair(self, root, snapshot, result):
        if result.get("failure_kind") == "pipeline-stage-failure":
            # A failed pipeline stage is as repairable as a failed check, but only
            # for commands the approved pipeline names, on the exact candidate.
            pipeline = snapshot.get("pipeline") or {}
            allowed = [
                step
                for stage in pipeline.get("change", {}).values()
                for step in stage["steps"]
            ]
            candidate = (
                json.loads(root["candidate_commits"])
                .get(root["repo"], {})
                .get("commit")
            )
            ran = [s for s in result.get("stages", []) if s.get("argv")]
            return bool(ran) and all(
                s["argv"] in allowed and s["candidate"] == candidate for s in ran
            )
        if result.get("failure_kind") != "canonical-check-failure":
            return False
        checks = result.get("checks")
        expected = snapshot["source"]["checks"]
        candidate = (
            json.loads(root["candidate_commits"]).get(root["repo"], {}).get("commit")
        )
        if not isinstance(checks, list) or len(checks) != len(expected):
            return False
        for cid, check in zip(expected, checks, strict=True):
            if not isinstance(check, dict):
                return False
            # Repetition is valid only when explicitly present in the approved
            # sequence. No missing, extra or reordered execution can grant repair.
            if check.get("command") != cid:
                return False
            binding = snapshot["bindings"][cid]
            if (
                check.get("binding") != binding
                or check.get("argv") != binding["argv"]
                or check.get("candidate") != candidate
                or type(check.get("exit_code")) is not int
                or check["exit_code"] < 0
            ):
                return False
        return bool(candidate) and any(check["exit_code"] != 0 for check in checks)

    def _activate_repair(self, wid, failed_job, attempt_id):
        if json.loads(failed_job["spec_json"]).get("repair"):
            return False
        repairs = [
            j for j in self.jobs(wid) if json.loads(j["spec_json"]).get("repair")
        ]
        if not repairs or any(j["status"] != "standby" for j in repairs):
            return False
        # Every repair and follow-up was in the original approved graph. Failed evidence
        # stays archived; only a fresh candidate plus checks/review can satisfy acceptance.
        for job in self.jobs(wid):
            if job["kind"] in {"check", "review"} and not json.loads(
                job["spec_json"]
            ).get("repair"):
                self.store.execute(
                    "UPDATE jobs SET status='superseded_by_repair' WHERE id=?",
                    (job["id"],),
                )
        for job in repairs:
            self.store.execute(
                "UPDATE jobs SET status='ready' WHERE id=?", (job["id"],)
            )
        self.store.execute(
            "UPDATE work_items SET status='running',presentation_stage='Build' WHERE id=?",
            (wid,),
        )
        self.store.audit(
            "controller",
            "repair.activate",
            {
                "root": wid,
                "failed_attempt": attempt_id,
                "repair_jobs": [j["id"] for j in repairs],
            },
        )
        self._packet(wid)
        return True

    def required_jobs(self, wid):
        jobs = self.jobs(wid)
        repair_active = any(
            json.loads(j["spec_json"]).get("repair")
            and j["status"] not in {"standby", "not_needed"}
            for j in jobs
        )
        inactive_passes = {
            row["id"]
            for row in self.store.query(
                "SELECT id FROM remediation_passes WHERE root_id=? AND status IN ('failed','cancelled')",
                (wid,),
            )
        }
        return [
            j
            for j in jobs
            if not (
                json.loads(j["spec_json"]).get("repair")
                and j["status"] in {"standby", "not_needed"}
                or json.loads(j["spec_json"]).get("remediation_pass_id")
                and (
                    j["status"] == "not_needed"
                    or json.loads(j["spec_json"]).get("remediation_pass_id")
                    in inactive_passes
                )
                or j["status"] == "superseded_by_remediation"
                or repair_active
                and j["kind"] in {"check", "review"}
                and j["status"] == "superseded_by_repair"
            )
        ]

    _parse_role = staticmethod(parse_role)
