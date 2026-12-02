"""Interrupted steps: continue automatically when trivial, otherwise ask a person."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from dark_factory import artifacts
from dark_factory.control.base import ControllerCore, ControllerError, atomic
from dark_factory.execution.packages import identity
from dark_factory.resume_policy import CATEGORY_TEXT, Verdict, categorize, decide
from dark_factory.store import new_id, now_iso

QUESTION = {
    "type": "choice",
    "instructions": (
        "A step in an autonomous software factory stopped before it finished. "
        "Decide what should happen next. Resuming starts a new attempt of the same "
        "step from the work it saved, within the limits a person approved."
    ),
    "options": {
        "resume": "The interruption looks temporary or trivial, such as a lost "
        "worker, a provider or network hiccup or a malformed answer, and "
        "continuing from the saved work is likely to succeed",
        "ask": "A person should look first: the cause is unclear, or continuing "
        "may repeat the same failure",
        "stop": "Continuing is unlikely to help: the step looks stuck, is looping "
        "or is heading in the wrong direction",
    },
}


class InterruptionMixin(ControllerCore):
    """Record, classify and resolve interrupted attempts."""

    def _record_interruption(self, root, job, attempt_id, error, timed_out):
        """Called while settling an attempt; classification happens afterwards."""
        category = categorize(error or "", timed_out)
        self.store.execute(
            "UPDATE jobs SET status='interrupted' WHERE id=?", (job["id"],)
        )
        self.store.execute(
            "INSERT INTO interruptions(id,root_id,job_id,attempt_id,at,category,detail,outcome) VALUES (?,?,?,?,?,?,?,?)",
            (
                new_id("int"),
                root["id"],
                job["id"],
                attempt_id,
                now_iso(),
                category,
                (error or "")[:2000],
                "pending",
            ),
        )
        self.store.audit(
            "controller",
            "interruption",
            {
                "root": root["id"],
                "job": job["id"],
                "attempt": attempt_id,
                "category": category,
            },
        )
        self._packet(root["id"], f"interrupted: {CATEGORY_TEXT[category]}")

    def _resume_blockers(self, root, job):
        """Limits nobody may resume past; each is a code-enforced approval boundary."""
        blockers = []
        if not self._approval_current(root) and job["kind"] not in {"plan", "critique"}:
            blockers.append("approved inputs changed; a new plan is needed")
        snapshot = json.loads(root["snapshot_json"])
        if datetime.fromisoformat(snapshot["deadline"]) <= datetime.now(UTC):
            blockers.append("the work's approved time limit has passed")
        need = json.loads(job["spec_json"])["budget_cents"]
        if (
            root["spent_cents"] + root["reserved_cents"] + need
            > root["spending_ceiling_cents"]
        ):
            blockers.append("not enough approved budget is left for another attempt")
        return blockers

    def _automatic_resumes(self, job_id):
        return self.store.one(
            "SELECT COUNT(*) n FROM interruptions WHERE job_id=? AND outcome='auto_resumed' AND category NOT IN ('intervention','completion_continuation')",
            (job_id,),
        )["n"]

    def completion_continuations(self, job_id: str) -> int:
        row = self.store.one(
            "SELECT COUNT(*) n FROM interruptions WHERE job_id=? AND category='completion_continuation'",
            (job_id,),
        )
        return int(row["n"]) if row else 0

    @atomic
    def record_completion_review(
        self,
        wid: str,
        job_id: str,
        attempt_id: str,
        verdict: dict,
        guidance: str = "",
    ) -> dict:
        """Record a post-stop completion review decision, its cost, and any continuation guidance."""
        cents = verdict.get("cost_cents")
        if type(cents) is int and cents > 0:
            self.store.execute(
                "INSERT INTO costs(id,root_id,attempt_id,source,amount_cents,currency,status,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    new_id("cost"),
                    wid,
                    attempt_id,
                    "completion-reviewer",
                    cents,
                    "USD",
                    "reported",
                    now_iso(),
                ),
            )
            self.store.execute(
                "UPDATE work_items SET spent_cents=spent_cents+? WHERE id=?",
                (cents, wid),
            )
        intervention_id = None
        if verdict.get("verdict") == "continue" and guidance.strip():
            intervention_id = new_id("intv")
            self.store.execute(
                """INSERT INTO attempt_interventions
                (id,root_id,job_id,attempt_id,actor,message,status,created_at)
                VALUES (?,?,?,?,?,?,'pending',?)""",
                (
                    intervention_id,
                    wid,
                    job_id,
                    attempt_id,
                    "completion-reviewer",
                    guidance.strip()[:2000],
                    now_iso(),
                ),
            )
        self.store.audit(
            "completion-reviewer",
            "completion_review.decided",
            {
                "root": wid,
                "job_id": job_id,
                "attempt_id": attempt_id,
                "verdict": verdict.get("verdict"),
                "source": verdict.get("source"),
                "cost_cents": cents or 0,
                "missing_count": len(verdict.get("missing") or []),
                "intervention_id": intervention_id,
            },
        )
        return {"intervention_id": intervention_id, "verdict": verdict.get("verdict")}

    def _interruption_state(self, row):
        """Facts a decision agent may see: no credentials, bounded text."""
        job = self.store.one("SELECT * FROM jobs WHERE id=?", (row["job_id"],))
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (row["root_id"],))
        attempt = self.store.one(
            "SELECT * FROM attempts WHERE id=?", (row["attempt_id"],)
        )
        evidence = self.store.one(
            "SELECT payload_json FROM evidence WHERE attempt_id=?", (row["attempt_id"],)
        )
        output = json.loads(evidence[0]).get("output") or "" if evidence else ""
        spec = json.loads(job["spec_json"])
        started = datetime.fromisoformat(attempt["started_at"])
        ended = datetime.fromisoformat(attempt["ended_at"] or now_iso())
        return {
            "step": job["kind"],
            "role": spec.get("role"),
            "cause": CATEGORY_TEXT[row["category"]],
            "error": row["detail"],
            "attempts_of_this_step": self.store.one(
                "SELECT COUNT(*) n FROM attempts WHERE job_id=?", (job["id"],)
            )["n"],
            "automatic_resumes_used": self._automatic_resumes(job["id"]),
            "automatic_resumes_allowed": self.cfg.max_resumes,
            "minutes_run": round((ended - started).total_seconds() / 60, 1),
            "time_limit_minutes": round(spec["timeout_seconds"] / 60, 1),
            "attempt_cost_cents": attempt["cost_cents"],
            "step_budget_cents": spec["budget_cents"],
            "work_spent_cents": root["spent_cents"],
            "work_ceiling_cents": root["spending_ceiling_cents"],
            "output_tail": output[-2000:],
        }

    def _ask_decider(self, row):
        """Advice from the configured decision agent, or None. Never raises."""
        decider = self.cfg.decider
        if not decider:
            return None
        cmd = self.cfg.commands[decider["command"]]
        try:
            result = self.runner.run_json(
                cmd.command,
                "decide",
                {
                    "state": self._interruption_state(row),
                    "questions": {"next": QUESTION},
                },
                new_id("req"),
                cmd.timeout_seconds,
            )
            answer = result["evidence"]["answers"]["next"]
            self._record_decider_cost(row, result["evidence"])
            return {
                "agent": str(result["evidence"].get("agent", "decider")),
                "model": str(result["evidence"].get("model", "")),
                "decision": answer["choice"],
                "confidence": float(answer["confidence"]),
            }
        except Exception as exc:  # A decider never stops the factory.
            self.store.audit(
                "controller",
                "decider.unavailable",
                {"interruption": row["id"], "error": str(exc)[:500]},
            )
            return None

    def _record_decider_cost(self, row, evidence):
        """Charge what the decision agent reports it cost; never guess a figure."""
        usage = evidence.get("usage") or {}
        cents = usage.get("cost_cents")
        if type(cents) is not int or cents <= 0:
            return
        with self.store.transaction():
            self.store.execute(
                "INSERT INTO costs(id,root_id,attempt_id,source,amount_cents,currency,status,created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    new_id("cost"),
                    row["root_id"],
                    row["attempt_id"],
                    "decider:" + str(evidence.get("agent", "decider")),
                    cents,
                    "USD",
                    "reported",
                    now_iso(),
                ),
            )
            self.store.execute(
                "UPDATE work_items SET spent_cents=spent_cents+? WHERE id=?",
                (cents, row["root_id"]),
            )

    def settle_interruptions(self, actor="controller"):
        """Resume trivial interruptions and hand the rest to a person."""
        settled = 0
        for row in self.store.query(
            "SELECT * FROM interruptions WHERE outcome='pending' ORDER BY at,rowid"
        ):
            # The decision agent runs outside any transaction.
            advice = (
                None
                if row["category"]
                in {"intervention", "completion_continuation", "needs_attention"}
                else self._ask_decider(row)
            )
            with self.store.transaction(), self.decision():
                settled += self._apply_interruption(row["id"], advice, actor)
        return settled

    def _apply_interruption(self, interruption_id, advice, actor):
        row = self.store.one(
            "SELECT * FROM interruptions WHERE id=?", (interruption_id,)
        )
        if not row or row["outcome"] != "pending":
            return 0
        job = self.store.one("SELECT * FROM jobs WHERE id=?", (row["job_id"],))
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (row["root_id"],))
        if job["status"] != "interrupted" or root["status"] in {
            "cancelled",
            "failed",
            "rejected",
            "accepted",
        }:
            self._close_interruption(row["id"], "superseded", actor, None)
            return 1
        verdict = decide(
            row["category"],
            self._automatic_resumes(job["id"]),
            self.cfg.max_resumes,
            self._resume_blockers(root, job),
            advice,
            self.cfg.decider.get("min_confidence", 0.8),
        )
        if verdict.action == "resume":
            self._close_interruption(row["id"], "auto_resumed", actor, verdict)
            self.store.execute(
                "UPDATE jobs SET status='ready' WHERE id=?", (job["id"],)
            )
            self.store.execute(
                "UPDATE work_items SET status=? WHERE id=?",
                (
                    "planning" if job["kind"] in {"plan", "critique"} else "running",
                    root["id"],
                ),
            )
        else:
            self._close_interruption(row["id"], "asked", actor, verdict)
            self.store.execute(
                "UPDATE work_items SET status='interrupted' WHERE id=?", (root["id"],)
            )
        self._packet(root["id"])
        self.reconcile_continuations()
        return 1

    def _close_interruption(self, interruption_id, outcome, actor, verdict):
        self.store.execute(
            "UPDATE interruptions SET outcome=?,actor=?,decided_at=?,verdict_json=COALESCE(?,verdict_json) WHERE id=?",
            (
                outcome,
                actor,
                now_iso(),
                json.dumps(vars(verdict)) if isinstance(verdict, Verdict) else None,
                interruption_id,
            ),
        )
        self.store.audit(
            actor,
            "interruption." + outcome,
            {
                "interruption": interruption_id,
                **({"verdict": vars(verdict)} if isinstance(verdict, Verdict) else {}),
            },
        )

    def _asked(self, wid):
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not root or root["status"] != "interrupted":
            raise ControllerError("work is not waiting on an interrupted step")
        rows = self.store.query(
            "SELECT * FROM interruptions WHERE root_id=? AND outcome='asked'", (wid,)
        )
        if not rows:
            raise ControllerError("no interrupted step is waiting")
        return root, rows

    @atomic
    def continue_work(self, wid, actor):
        """A person resumes interrupted steps within the approved limits."""
        root, rows = self._asked(wid)
        self._require_human(actor, root)
        resumed_kinds = []
        for row in rows:
            job = self.store.one("SELECT * FROM jobs WHERE id=?", (row["job_id"],))
            resumed_kinds.append(job["kind"])
            blockers = self._resume_blockers(root, job)
            if blockers:
                raise ControllerError("cannot resume: " + "; ".join(blockers))
            self._close_interruption(row["id"], "resumed", actor, None)
            self.store.execute(
                "UPDATE jobs SET status='ready' WHERE id=?", (job["id"],)
            )
        status = (
            "planning"
            if not root["approved_digest"]
            and all(kind in {"plan", "critique"} for kind in resumed_kinds)
            else "running"
        )
        self.store.execute("UPDATE work_items SET status=? WHERE id=?", (status, wid))
        self._packet(wid)
        self.reconcile_continuations()

    @atomic
    def stop_work(self, wid, actor, reason="stopped after an interruption"):
        """A person stops interrupted work; it needs a new plan to continue."""
        root, rows = self._asked(wid)
        self._require_human(actor, root)
        remediation_passes = set()
        non_remediation = False
        stopped_job_id = None
        for row in rows:
            self._close_interruption(row["id"], "stopped", actor, None)
            self.store.execute(
                "UPDATE jobs SET status='failed' WHERE id=?", (row["job_id"],)
            )
            job = self.store.one(
                "SELECT spec_json FROM jobs WHERE id=?", (row["job_id"],)
            )
            pass_id = (
                json.loads(job["spec_json"]).get("remediation_pass_id") if job else None
            )
            if pass_id:
                remediation_passes.add(pass_id)
                stopped_job_id = row["job_id"]
            else:
                non_remediation = True
        self.store.audit(actor, "stop", {"work_item_id": wid, "reason": reason})
        if not non_remediation and len(remediation_passes) == 1:
            self._fail_remediation_pass(
                wid,
                next(iter(remediation_passes)),
                reason,
                failed_job_id=stopped_job_id,
            )
        else:
            self._fail_root(wid, reason)
        self.reconcile_continuations()

    @atomic
    def intervene(self, wid, message, actor, attempt_id=None):
        """Inject operator guidance into a running, interrupted, or queued agent step."""
        if not isinstance(message, str) or not message.strip():
            raise ControllerError("intervention message is required")
        text = message.strip()[:8000]
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not root:
            raise ControllerError("work item not found")
        if root["status"] in {"accepted", "failed", "rejected", "cancelled"}:
            raise ControllerError(
                f"cannot intervene on terminal work item ({root['status']})"
            )
        self._require_human(actor, root)
        active = (
            self.store.one(
                """SELECT a.*, j.kind job_kind FROM attempts a JOIN jobs j ON j.id=a.job_id
                WHERE j.work_item_id=? AND a.status IN ('leased','running')
                ORDER BY a.started_at DESC,a.rowid DESC LIMIT 1""",
                (wid,),
            )
            if not attempt_id
            else self.store.one(
                """SELECT a.*, j.kind job_kind FROM attempts a JOIN jobs j ON j.id=a.job_id
                WHERE a.id=? AND j.work_item_id=?""",
                (attempt_id, wid),
            )
        )
        target_job_id = None
        target_attempt_id = None
        mode = "queued"
        if active and active["status"] in {"leased", "running"}:
            target_job_id = active["job_id"]
            target_attempt_id = active["id"]
            mode = "live_checkpoint_resume"
        elif root["status"] == "interrupted":
            interrupted = self.store.one(
                "SELECT job_id,attempt_id FROM interruptions WHERE root_id=? AND outcome='asked' ORDER BY at DESC LIMIT 1",
                (wid,),
            )
            if interrupted:
                target_job_id = interrupted["job_id"]
                target_attempt_id = interrupted["attempt_id"]
                mode = "resume_interrupted"
        if not target_job_id:
            next_job = self.store.one(
                "SELECT id FROM jobs WHERE work_item_id=? AND status IN ('ready','blocked','interrupted') ORDER BY position,rowid LIMIT 1",
                (wid,),
            )
            if not next_job:
                raise ControllerError("no active or pending job to intervene on")
            target_job_id = next_job["id"]

        intervention_id = new_id("intv")
        self.store.execute(
            """INSERT INTO attempt_interventions
            (id,root_id,job_id,attempt_id,actor,message,status,created_at)
            VALUES (?,?,?,?,?,?,'pending',?)""",
            (
                intervention_id,
                wid,
                target_job_id,
                target_attempt_id,
                actor,
                text,
                now_iso(),
            ),
        )
        if mode == "live_checkpoint_resume" and target_attempt_id:
            self.store.set_op(f"intervene:{target_attempt_id}", intervention_id, actor)
        elif mode == "resume_interrupted":
            self.continue_work(wid, actor)
        self.store.audit(
            actor,
            "attempt.intervene",
            {
                "root": wid,
                "intervention_id": intervention_id,
                "job_id": target_job_id,
                "attempt_id": target_attempt_id,
                "mode": mode,
            },
        )
        return {
            "intervention_id": intervention_id,
            "work_item_id": wid,
            "job_id": target_job_id,
            "attempt_id": target_attempt_id,
            "mode": mode,
        }

    def _resume_input(self, job_id, attempt_id):
        """Claim-time link from a resumed step to the attempt it continues."""
        row = self.store.one(
            "SELECT * FROM interruptions WHERE job_id=? AND outcome IN ('auto_resumed','resumed') AND resumed_by_attempt IS NULL ORDER BY at DESC LIMIT 1",
            (job_id,),
        )
        if not row:
            return None
        root = self.store.one(
            "SELECT w.* FROM work_items w JOIN jobs j ON j.work_item_id=w.id WHERE j.id=?",
            (job_id,),
        )
        candidate_digest = identity(json.loads(root["candidate_commits"] or "{}"))
        previous = self.store.one(
            "SELECT id,archive_path,result_json FROM attempts WHERE id=?",
            (row["attempt_id"],),
        )
        result = json.loads(previous["result_json"] or "{}")
        archive = None
        checkpoint_id = None
        # Rank sources by attempt chronology. Within one attempt its verified
        # teardown archive is fuller than any earlier milestone.
        for source in self.store.query(
            "SELECT id,archive_path,result_json FROM attempts WHERE job_id=? AND id<>? "
            "ORDER BY rowid DESC",
            (job_id, attempt_id),
        ):
            if source["archive_path"]:
                try:
                    self._verified_archive(source["id"], source["archive_path"])
                    previous, archive = source, source["archive_path"]
                    result = json.loads(source["result_json"] or "{}")
                    break
                except Exception as exc:
                    self.store.audit(
                        "controller",
                        "resume.archive_rejected",
                        {"attempt": source["id"], "error": str(exc)[:300]},
                    )
            checkpoint = self.store.one(
                """SELECT * FROM attempt_checkpoints
                WHERE attempt_id=? AND plan_digest=? AND candidate_digest=?
                ORDER BY sequence DESC,rowid DESC LIMIT 1""",
                (
                    source["id"],
                    root["approved_digest"],
                    candidate_digest,
                ),
            )
            if checkpoint:
                try:
                    path = self.store.resolve_path(checkpoint["path"])
                    metadata = artifacts.verify(path)
                    if (
                        artifacts.digest(path / "manifest.json")
                        != checkpoint["manifest_digest"]
                        or metadata.get("plan_digest") != root["approved_digest"]
                        or metadata.get("candidate_digest") != candidate_digest
                    ):
                        raise ValueError("checkpoint binding changed")
                    archive = checkpoint["path"]
                    checkpoint_id = checkpoint["id"]
                    previous = source
                    result = json.loads(previous["result_json"] or "{}")
                    break
                except Exception as exc:
                    self.store.audit(
                        "controller",
                        "resume.checkpoint_rejected",
                        {"checkpoint": checkpoint["id"], "error": str(exc)[:300]},
                    )
                    archive = None
        self.store.execute(
            "UPDATE interruptions SET resumed_by_attempt=? WHERE id=?",
            (attempt_id, row["id"]),
        )
        return {
            "attempt": previous["id"],
            "archive": archive,
            "checkpoint": checkpoint_id,
            "category": row["category"],
            "detail": row["detail"],
            "session_id": result.get("session_id"),
        }
