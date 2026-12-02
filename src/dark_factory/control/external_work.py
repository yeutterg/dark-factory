"""Work started by an outside coding agent, carried through the same pipeline.

The agent is a client of the factory, not a way around it. It works from an issue,
an approved plan and a worktree the factory owns; the factory then builds, tests and
reviews the exact commit and opens the pull request. A contributor can start work and
submit plans and candidates; it cannot approve, accept or change configuration.
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from dark_factory.adapters.git.local import clone, git
from dark_factory.adapters.harness.external import tree_fingerprint
from dark_factory.control.base import ControllerCore, ControllerError, atomic
from dark_factory.execution.policy import (
    effective_routes,
    effective_soft_load,
    permitted_routes_by_role,
    selected_route,
    validate_route_overrides,
)
from dark_factory.models import TERMINAL_ROOT
from dark_factory.store import new_id, now_iso

EXTERNAL_DIR = "external"
SUBMISSION_DIR = "external-submissions"
RECOVERY_DIR = "external-recovery"


class ExternalWorkMixin(ControllerCore):
    def ui_open(
        self,
        mode="tui",
        work_item_id=None,
        backend=None,
        actor="contributor",
    ):
        if work_item_id and not self.store.one(
            "SELECT id FROM work_items WHERE id=?", (work_item_id,)
        ):
            raise ControllerError("work item not found")
        from dark_factory.ui.launcher import open_ui

        result = open_ui(
            self.cfg,
            mode=mode,
            work_item_id=work_item_id,
            backend=backend,
        )
        self.store.audit(
            actor,
            "ui.open",
            {
                "mode": mode,
                "backend": result.get("backend"),
                "work_item_id": work_item_id,
                "opened": result.get("opened"),
            },
        )
        return result

    def _external_row(self, wid):
        return self.store.one("SELECT * FROM external_work WHERE root_id=?", (wid,))

    def _owned(self, wid, actor):
        row = self._external_row(wid)
        if not row:
            raise ControllerError("this work did not start through work-start")
        if row["actor"] != actor:
            raise ControllerError("this work belongs to another contributor")
        return row

    # ---- dispatch hooks ---------------------------------------------------------

    def _external_dispatch(self, root, job, spec):
        """None for ordinary work, "wait" while the agent has not delivered, else its inputs."""
        ext = self._external_row(root["id"])
        if not ext:
            return None
        if job["kind"] == "plan" and spec.get("role") == "planner":
            if ext["proposal_json"]:
                return {"actor": ext["actor"], "proposal_json": ext["proposal_json"]}
            return None  # The factory's planner drafts the plan.
        if job["kind"] == "implement":
            snapshot = json.loads(root["snapshot_json"] or "{}")
            mode = snapshot.get("execution_mode", ext["execution_mode"])
            if mode == "factory":
                return None
            submission = self._next_submission(root, ext)
            if submission is None:
                return "wait"
            return {
                "actor": ext["actor"],
                "worktree": submission["path"],
                "submission": {
                    "seq": submission["seq"],
                    "digest": submission["digest"],
                },
            }
        return None

    def _next_submission(self, root, ext):
        """The oldest captured submission still bound to the approved plan, verified."""
        snapshot = json.loads(root["snapshot_json"])
        for row in self.store.query(
            "SELECT * FROM external_submissions WHERE root_id=? AND consumed=0 ORDER BY seq",
            (root["id"],),
        ):
            reason = None
            if (
                row["plan_digest"] != root["approved_digest"]
                or row["base"] != snapshot["base"]
            ):
                reason = "stale: the plan or base changed after it was submitted"
            elif (
                not Path(row["path"]).is_dir()
                or tree_fingerprint(Path(row["path"])) != row["digest"]
            ):
                reason = "tampered: the captured tree no longer matches its digest"
            if reason is None:
                return row
            self.store.execute(
                "UPDATE external_submissions SET consumed=2 WHERE root_id=? AND seq=?",
                (root["id"], row["seq"]),
            )
            self.store.audit(
                ext["actor"],
                "work.submission_refused",
                {"root": root["id"], "seq": row["seq"], "reason": reason},
            )
        return None

    def _external_consume(self, wid, spec):
        if spec.get("kind") == "plan":
            self.store.execute(
                "UPDATE external_work SET proposal_json=NULL WHERE root_id=?", (wid,)
            )
        else:
            seq = self.store.one(
                "SELECT MIN(seq) s FROM external_submissions WHERE root_id=? AND consumed=0",
                (wid,),
            )["s"]
            self.store.execute(
                "UPDATE external_submissions SET consumed=1 WHERE root_id=? AND seq=?",
                (wid, seq),
            )

    # ---- the contributor's commands ----------------------------------------------

    def work_routes(self, actor=None):
        """Return the operator-approved route catalog grouped by role (no secrets or paths)."""
        defaults = effective_routes(self.cfg)
        by_role = permitted_routes_by_role(self.cfg)
        roles = {}
        for role, route_ids in by_role.items():
            default_id = defaults[role]
            roles[role] = [
                {
                    "route_id": rid,
                    "role": self.cfg.routes[rid].role,
                    "harness": self.cfg.routes[rid].harness,
                    "model": self.cfg.routes[rid].model,
                    "effort": self.cfg.routes[rid].effort,
                    "max_cents": self.cfg.routes[rid].max_cents,
                    "evidence_kind": self.cfg.routes[rid].evidence_kind,
                    "is_default": rid == default_id,
                }
                for rid in route_ids
            ]
        return {
            "roles": roles,
            "defaults": defaults,
            "require_distinct_reviewer_model": bool(
                self.cfg.raw.get("operators", {}).get(
                    "require_distinct_reviewer_model", False
                )
            ),
        }

    def work_start(
        self,
        repo,
        number,
        actor,
        title="",
        body="",
        execution_mode="external",
        local=False,
    ):
        if execution_mode not in {"external", "factory"}:
            raise ControllerError("execution_mode must be 'external' or 'factory'")
        known = {r["id"] for r in self.store.query("SELECT id FROM work_items")}
        if local:
            if repo not in self.cfg.repositories:
                raise ControllerError("intake repository is not configured")
            if type(number) is not int or number <= 0:
                raise ControllerError(
                    "local work item number must be a positive integer"
                )
            clean_title = title.strip() if isinstance(title, str) else ""
            clean_body = body.strip() if isinstance(body, str) else ""
            if not clean_title or not clean_body:
                raise ControllerError(
                    "local work_start requires non-empty title and body"
                )
            external_id = f"local:{repo}:issue:{number}"
            with self.store.transaction():
                existing = self.store.one(
                    "SELECT id FROM work_items WHERE external_id=?",
                    (external_id,),
                )
                if existing:
                    wid = existing["id"]
                else:
                    wid = new_id("wi")
                    self.store.execute(
                        """INSERT INTO work_items
                        (id,external_id,url,title,body,parent_id,repo,status,is_root,iteration,origin,created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            wid,
                            external_id,
                            "",
                            clean_title,
                            clean_body,
                            None,
                            repo,
                            "selected",
                            1,
                            None,
                            "local",
                            now_iso(),
                        ),
                    )
                    self.store.audit(
                        actor,
                        "intake.local",
                        {
                            "id": wid,
                            "repo": repo,
                            "number": number,
                            "external_id": external_id,
                        },
                    )
        else:
            # Tracker-backed intake names only the repository and the issue number: a
            # title in the request makes the tracker treat it as fixture data, which live
            # routes refuse. Fixtures are built explicitly, and only in simulation.
            issue: dict = {"repo": repo, "number": number}
            simulation_only = all(
                route.evidence_kind == "simulation"
                for route in self.cfg.routes.values()
            )
            if simulation_only and (title or body):
                issue.update(title=title, body=body, is_root=True)
            wid = self.intake_issues([issue], actor)[0]
        existing_external = self._external_row(wid)
        if wid in known and not self._external_row(wid):
            # A contributor may not take over work an operator started or a person
            # already decided on; only a root it created is its own.
            raise ControllerError(
                "that issue already has a root the factory did not start for you; "
                "ask an operator"
            )
        self.store.execute(
            "INSERT OR IGNORE INTO external_work(root_id,actor,execution_mode,created_at) VALUES (?,?,?,?)",
            (wid, actor, execution_mode, now_iso()),
        )
        ext = self._owned(wid, actor)
        if existing_external and ext["execution_mode"] != execution_mode:
            raise ControllerError(
                "work_start cannot change an existing root's execution mode"
            )
        return self.work_status(wid, actor)

    @atomic
    def work_plan(
        self, wid, actor, proposal=None, execution_mode=None, route_overrides=None
    ):
        """Submit a plan draft, or ask the factory's planner for one. Critique and a
        person's approval follow either way; no code is written before that."""
        self._owned(wid, actor)
        root = self.store.one("SELECT snapshot_json FROM work_items WHERE id=?", (wid,))
        if (execution_mode is not None or route_overrides is not None) and root[
            "snapshot_json"
        ]:
            raise ControllerError(
                "work item is not eligible: execution mode and routes are pinned "
                "once planning has started"
            )
        if execution_mode is not None:
            if execution_mode not in {"external", "factory"}:
                raise ControllerError("execution_mode must be 'external' or 'factory'")
            self.store.execute(
                "UPDATE external_work SET execution_mode=? WHERE root_id=?",
                (execution_mode, wid),
            )
        if route_overrides is not None:
            clean_routes = validate_route_overrides(self.cfg, route_overrides)
            self.store.execute(
                "UPDATE external_work SET requested_routes_json=? WHERE root_id=?",
                (json.dumps(clean_routes), wid),
            )
        if proposal is not None:
            if not isinstance(proposal, dict):
                raise ControllerError("a plan draft must be a JSON object")
            self.store.execute(
                "UPDATE external_work SET proposal_json=? WHERE root_id=?",
                (json.dumps(proposal), wid),
            )
        self.start_planning(wid, actor)
        return self.work_status(wid, actor)

    @atomic
    def work_checkout(self, wid, actor):
        """A worktree the factory owns, at the approved base. Edit only there."""
        ext = self._owned(wid, actor)
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if root["status"] not in {"approved", "running"} or not root["approved_digest"]:
            raise ControllerError(
                "no worktree until a person approves the plan "
                f"(status: {root['status']})"
            )
        snapshot = json.loads(root["snapshot_json"])
        path = self.cfg.state_dir / EXTERNAL_DIR / wid
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            clone(Path(snapshot["input_repo"]), path, snapshot["base"])
        self.store.execute(
            "UPDATE external_work SET worktree=? WHERE root_id=?", (str(path), wid)
        )
        return {
            "work_item_id": wid,
            "worktree": str(path),
            "base": snapshot["base"],
            "base_commit": snapshot["base"],
            "repo_url": snapshot["source"].get("remote", ""),
            "branch_suggestion": f"dark-factory/contrib/{wid}/1",
            "allowed_paths": snapshot["source"]["allowed_paths"],
            "protected_paths": snapshot["source"].get("protected_paths", []),
            "contributor": ext["actor"],
        }

    @atomic
    def work_submit(self, wid, actor, bundle=None):
        """Capture the worktree as an immutable submission. Edits made afterwards, by
        the agent or anyone, cannot change what the factory builds and reviews."""
        self._owned(wid, actor)
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if root["status"] not in {"approved", "running"} or not root["approved_digest"]:
            raise ControllerError(
                f"nothing to submit to (status: {root['status']}); get the plan approved"
            )
        ext = self._external_row(wid)
        snapshot = json.loads(root["snapshot_json"] or "{}")
        if snapshot.get("execution_mode", ext["execution_mode"]) != "external":
            raise ControllerError(
                "work_submit is only allowed when execution_mode is 'external'"
            )
        if self.store.one(
            "SELECT 1 FROM external_submissions WHERE root_id=? AND consumed=0", (wid,)
        ):
            raise ControllerError("a candidate is already waiting to be checked")
        bundle_tree = None
        temporary = None
        if bundle is not None:
            import base64
            import binascii
            import tempfile

            from dark_factory.execution.packages import MAX_BYTES

            try:
                raw = base64.b64decode(bundle, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ControllerError("submission bundle is not valid base64") from exc
            if not raw or len(raw) > MAX_BYTES:
                raise ControllerError("submission bundle exceeds the transport limit")
            temporary = Path(
                tempfile.mkdtemp(prefix="submission-", dir=self.cfg.state_dir)
            )
            bundle_path = temporary / "candidate.bundle"
            bundle_path.write_bytes(raw)
            snapshot = json.loads(root["snapshot_json"])
            try:
                bundle_tree = temporary / "tree"
                clone(Path(snapshot["input_repo"]), bundle_tree, snapshot["base"])
                git(bundle_tree, "bundle", "verify", str(bundle_path))
                git(bundle_tree, "fetch", str(bundle_path), "HEAD")
                git(bundle_tree, "checkout", "--detach", "FETCH_HEAD")
                if not self._contained_submission_base(
                    bundle_tree, snapshot["base"], "FETCH_HEAD"
                ):
                    raise ControllerError(
                        "submission bundle does not descend from the approved base"
                    )
            except BaseException:
                shutil.rmtree(temporary, ignore_errors=True)
                raise
        elif not ext["worktree"] or not Path(ext["worktree"]).is_dir():
            raise ControllerError("run work-checkout first or submit a git bundle")
        seq = (
            self.store.one(
                "SELECT COALESCE(MAX(seq),0) n FROM external_submissions WHERE root_id=?",
                (wid,),
            )["n"]
            + 1
        )
        captured = self.cfg.state_dir / SUBMISSION_DIR / wid / str(seq)
        captured.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(
                bundle_tree or Path(ext["worktree"]),
                captured,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git"),
            )
        finally:
            if temporary is not None:
                shutil.rmtree(temporary, ignore_errors=True)
        snapshot = json.loads(root["snapshot_json"])
        self.store.execute(
            "INSERT INTO external_submissions(root_id,seq,path,digest,plan_digest,base,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                wid,
                seq,
                str(captured),
                tree_fingerprint(captured),
                root["approved_digest"],
                snapshot["base"],
                now_iso(),
            ),
        )
        self.store.audit(actor, "work.submit", {"root": wid, "seq": seq})
        if bundle_tree:
            shutil.rmtree(bundle_tree.parent, ignore_errors=True)
        return self.work_status(wid, actor)

    @staticmethod
    def _contained_submission_base(repository, base, head):
        try:
            git(repository, "merge-base", "--is-ancestor", base, head)
            return True
        except Exception:
            return False

    def work_status(self, wid, actor=None):
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not root:
            raise ControllerError("work item not found")
        ext = self._owned(wid, actor) if actor is not None else self._external_row(wid)
        view = self.continuation(wid)
        candidate = json.loads(root["candidate_commits"] or "{}").get(root["repo"], {})
        snapshot = json.loads(root["snapshot_json"] or "{}")
        if "route_overrides" in snapshot:
            overrides = snapshot["route_overrides"]
        elif ext:
            overrides = json.loads(ext["requested_routes_json"] or "{}")
        else:
            overrides = {}
        mode = snapshot.get("execution_mode") or (
            ext["execution_mode"] if ext else "factory"
        )
        external = self._external(wid, root) if root["snapshot_json"] else {}
        review_phase = external.get("review_phase")
        awaiting_submission = bool(
            ext
            and mode == "external"
            and root["approved_digest"]
            and root["status"] in {"approved", "running"}
            and not self.store.one(
                "SELECT 1 FROM external_submissions WHERE root_id=? AND consumed=0",
                (wid,),
            )
        )
        ready_for_review = (
            root["status"] == "awaiting_review" and review_phase != "pending"
        )
        has_worktree = bool(ext and ext["worktree"])
        plan_doc = json.loads(root["plan_json"] or "{}")
        packet_doc = json.loads(root["packet_json"] or "{}")
        questions = plan_doc.get("needs_input") or packet_doc.get("needs_input") or []
        paused_reason = None
        if root["status"] == "interrupted":
            interruption = self.store.one(
                "SELECT category, detail FROM interruptions WHERE root_id=? "
                "ORDER BY at DESC, id DESC LIMIT 1",
                (wid,),
            )
            if interruption:
                from dark_factory.resume_policy import CATEGORY_TEXT

                paused_reason = interruption["detail"] or CATEGORY_TEXT.get(
                    interruption["category"], interruption["category"]
                )
        next_step = self._compute_next_step(
            status=root["status"],
            execution_mode=mode,
            ready_for_review=ready_for_review,
            review_phase=review_phase,
            awaiting_submission=awaiting_submission,
            has_worktree=has_worktree,
            work_item_id=wid,
            questions=questions,
            paused_reason=paused_reason,
        )
        dispatch_blocked = (
            self._worker_capacity_blockers(wid)
            if next_step["who_acts"] == "worker"
            else []
        )
        if dispatch_blocked:
            next_step = {
                **next_step,
                "dispatch_blocked": dispatch_blocked,
                "guidance": (
                    f"{next_step['guidance']} Waiting on worker capacity: "
                    + "; ".join(dispatch_blocked)
                    + "."
                ),
            }
        result = {
            "work_item_id": wid,
            "status": root["status"],
            "ready_for_review": ready_for_review,
            "stage": root["presentation_stage"],
            "next": view.get("next_action"),
            "next_step": next_step,
            "dispatch_blocked": dispatch_blocked,
            "candidate": candidate.get("commit"),
            "pull_request": self._created_pr(wid, root["repo"]),
            "contributor": ext["actor"] if ext else None,
            "execution_mode": mode,
            "route_overrides": overrides,
            "effective_routes": snapshot.get("effective_routes")
            or effective_routes(self.cfg, overrides),
            "review_phase": review_phase,
            "outstanding_reviewers": external.get("outstanding_reviewers", []),
            "open_findings": external.get("unresolved_findings", []),
            "awaiting_submission": awaiting_submission,
        }
        if questions:
            result["questions"] = questions
        if paused_reason:
            result["paused_reason"] = paused_reason
        worker_pressure = self._worker_pressure()
        if worker_pressure:
            result["worker_pressure"] = worker_pressure
        return result

    def _worker_pressure(self) -> list[dict]:
        pressure = []
        for row in self.store.query(
            "SELECT id, telemetry_json FROM workers ORDER BY id"
        ):
            try:
                telemetry = json.loads(row["telemetry_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if telemetry.get("pressure") not in {None, "healthy"}:
                pressure.append({"worker": row["id"], **telemetry})
        return pressure

    def _worker_capacity_blockers(self, wid=None) -> list[str]:
        """Return reasons when every connected configured worker is capacity-throttled."""
        if not self.cfg.workers:
            return []
        rows = {
            r["id"]: r
            for r in self.store.query(
                "SELECT id, last_heartbeat, telemetry_json, busy FROM workers"
            )
        }
        blockers: list[str] = []
        has_unthrottled = False
        connected_pressures: list[str] = []
        for worker_id, settings in self.cfg.workers.items():
            row = rows.get(worker_id)
            if not row:
                continue
            try:
                telemetry = json.loads(row["telemetry_json"] or "{}")
            except (TypeError, ValueError):
                telemetry = {}
            if not isinstance(telemetry, dict) or not telemetry:
                has_unthrottled = True
                continue
            connected_pressures.append(telemetry.get("pressure", "healthy"))
            reasons: list[str] = []
            max_load = float(settings.get("max_load", 0.8))
            min_free_gb = float(settings.get("min_free_gb", 2))
            if "load" in telemetry:
                try:
                    load = float(telemetry["load"])
                    if load > max_load:
                        reasons.append(
                            f"load {load:.2f} exceeds max_load {max_load:.2f}"
                        )
                except (TypeError, ValueError):
                    pass
            if "free_gb" in telemetry:
                try:
                    free_gb = float(telemetry["free_gb"])
                    if free_gb < min_free_gb:
                        reasons.append(
                            f"free disk {free_gb:.1f} GB below min_free_gb {min_free_gb:.1f} GB"
                        )
                except (TypeError, ValueError):
                    pass
            if reasons:
                blockers.append(f"{worker_id}: " + "; ".join(reasons))
            elif telemetry.get("pressure") == "finishing_only":
                load = float(telemetry.get("load", 0))
                soft_load = effective_soft_load(settings)
                blockers.append(
                    f"{worker_id}: pressured (finishing_only), load {load:.2f} "
                    f"exceeds soft_load {soft_load:.2f}"
                )
            else:
                has_unthrottled = True
        waiting_new = bool(
            self.store.one(
                "SELECT 1 FROM jobs WHERE kind IN ('plan','implement') AND status='ready' "
                + ("AND work_item_id=? " if wid else "")
                + "LIMIT 1",
                (wid,) if wid else (),
            )
        )
        all_finishing = bool(connected_pressures) and all(
            value == "finishing_only" for value in connected_pressures
        )
        if all_finishing and not waiting_new:
            return []
        return [] if has_unthrottled else blockers

    @staticmethod
    def _compute_next_step(
        *,
        status: str,
        execution_mode: str,
        ready_for_review: bool,
        review_phase: str | None,
        awaiting_submission: bool,
        has_worktree: bool,
        work_item_id: str | None = None,
        questions: list[dict] | None = None,
        paused_reason: str | None = None,
    ) -> dict[str, object]:
        wid_hint = work_item_id or "<work_item_id>"
        if status == "selected":
            return {
                "who_acts": "mcp",
                "next_tool": "work_plan",
                "missing": ["plan"],
                "guidance": (
                    "Ready to start planning. Call work_plan to draft a plan "
                    "for this task."
                ),
            }
        if status == "planning":
            return {
                "who_acts": "worker",
                "next_tool": "work_wait",
                "missing": ["plan and review to finish"],
                "guidance": (
                    "Drafting and checking the plan now. Wait with work_wait "
                    "until it is ready for approval."
                ),
            }
        if status == "awaiting_approval":
            return {
                "who_acts": "human",
                "next_tool": "work_wait",
                "missing": ["human plan approval"],
                "guidance": (
                    "Plan is ready for your approval. Approve it in the TUI (press y) "
                    f"or CLI (`dark-factory approve {wid_hint}`) so coding can start."
                ),
            }
        if status in {"approved", "running"}:
            if awaiting_submission:
                tool = "work_submit" if has_worktree else "work_checkout"
                return {
                    "who_acts": "mcp",
                    "next_tool": tool,
                    "missing": ["code changes"],
                    "guidance": (
                        "Finish your edits in the worktree and submit them with work_submit."
                        if has_worktree
                        else "Call work_checkout to open the worktree, make your changes, "
                        "then submit them with work_submit."
                    ),
                }
            return {
                "who_acts": "worker",
                "next_tool": "work_wait",
                "missing": ["coding, tests, and code review"],
                "guidance": (
                    "Coding, running checks, and reviewing the changes now. "
                    "Wait with work_wait until it is ready for your review."
                ),
            }
        if status == "awaiting_review":
            if ready_for_review:
                return {
                    "who_acts": "mcp",
                    "next_tool": "work_review_bundle",
                    "missing": ["review and final acceptance"],
                    "guidance": (
                        "Changes passed checks and review. Call work_review_bundle to "
                        "inspect the diff, send feedback with work_feedback if anything "
                        "needs fixing, or accept it in the TUI/CLI."
                    ),
                }
            return {
                "who_acts": "worker",
                "next_tool": "work_wait",
                "missing": ["external PR checks or reviews"],
                "guidance": (
                    f"Waiting on external review ({review_phase or 'pending'}). "
                    "Call work_wait."
                ),
            }
        if status == "interrupted":
            if questions:
                first = questions[0] if isinstance(questions[0], dict) else {}
                q_text = str(first.get("question") or "").strip()
                rec = str(first.get("recommendation") or "").strip()
                summary = f" {q_text}" if q_text else ""
                if rec:
                    summary += f" Recommendation: {rec}"
                return {
                    "who_acts": "human",
                    "next_tool": "work_wait",
                    "missing": [
                        str(q.get("question") or "answer to planner question")
                        for q in questions
                        if isinstance(q, dict)
                    ]
                    or ["answer to planner question"],
                    "guidance": (
                        f"Paused with a question before coding can start.{summary} "
                        f"Answer with `dark-factory answer {wid_hint} --message '...'` "
                        "or press y in the TUI to continue."
                    ),
                }
            reason_text = f": {paused_reason}" if paused_reason else ""
            return {
                "who_acts": "human",
                "next_tool": "work_wait",
                "missing": ["human decision to resume or stop"],
                "guidance": (
                    f"Paused{reason_text}. Resume with `dark-factory continue-work {wid_hint}`, "
                    f"send guidance with `dark-factory intervene {wid_hint} --message '...'`, "
                    f"or replan with `dark-factory answer {wid_hint} --message '...'`."
                ),
            }
        if status == "accepted":
            return {
                "who_acts": "done",
                "next_tool": None,
                "missing": [],
                "guidance": "Accepted and complete.",
            }
        return {
            "who_acts": "done",
            "next_tool": None,
            "missing": [],
            "guidance": f"Ended with status '{status}'. Replan with `dark-factory plan {wid_hint}` if you want to try again.",
        }

    def work_next(self, wid=None, actor=None):
        """Self-guiding status helper: reports the exact next step and what is missing."""
        if wid:
            status = self.work_status(wid, actor)
            out = {
                "work_item_id": wid,
                "status": status["status"],
                "execution_mode": status["execution_mode"],
                "ready_for_review": status["ready_for_review"],
                **status["next_step"],
            }
            if status.get("questions"):
                out["questions"] = status["questions"]
            if status.get("paused_reason"):
                out["paused_reason"] = status["paused_reason"]
            return out
        rows = self.store.query(
            """SELECT e.root_id,w.repo,w.title,w.status
               FROM external_work e JOIN work_items w ON w.id=e.root_id
               WHERE (? IS NULL OR e.actor=?)
                 AND w.status NOT IN ('accepted','failed','rejected','cancelled')
               ORDER BY e.created_at DESC LIMIT 10""",
            (actor, actor),
        )
        active = []
        for row in rows:
            st = self.work_status(row["root_id"], actor)
            entry = {
                "work_item_id": row["root_id"],
                "repo": row["repo"],
                "title": row["title"],
                "status": st["status"],
                **st["next_step"],
            }
            if st.get("questions"):
                entry["questions"] = st["questions"]
            if st.get("paused_reason"):
                entry["paused_reason"] = st["paused_reason"]
            active.append(entry)
        if active:
            top = active[0]
            out = {
                "configured_repositories": list(self.cfg.repositories),
                "active_work_items": active,
                "work_item_id": top["work_item_id"],
                "who_acts": top["who_acts"],
                "next_tool": top["next_tool"],
                "missing": top["missing"],
                "guidance": top["guidance"],
                "dispatch_blocked": top.get("dispatch_blocked", []),
            }
            if top.get("questions"):
                out["questions"] = top["questions"]
            if top.get("paused_reason"):
                out["paused_reason"] = top["paused_reason"]
            return out
        return {
            "configured_repositories": list(self.cfg.repositories),
            "active_work_items": [],
            "work_item_id": None,
            "who_acts": "mcp",
            "next_tool": "work_start",
            "missing": ["active work item"],
            "guidance": (
                "No active work item. Call work_start with repo, issue number, "
                "title, body, and execution_mode='factory' to begin."
            ),
        }

    # ---- handback, review bundle, and remediation --------------------------------

    def work_wait(self, wid, actor=None, until_states=None, timeout_seconds=30):
        """Bounded poll waiting for a root to reach one of ``until_states``."""
        targets = set(
            until_states
            or [
                "awaiting_approval",
                "ready_for_review",
                "awaiting_review",
                "accepted",
                "failed",
                "rejected",
                "cancelled",
                "interrupted",
            ]
        )
        timeout = min(max(0.0, float(timeout_seconds)), 20.0)
        deadline = time.monotonic() + timeout
        while True:
            status = self.work_status(wid, actor)
            reached = (
                ("ready_for_review" in targets and status["ready_for_review"])
                or (
                    status["status"] == "awaiting_review"
                    and "awaiting_review" in targets
                    and status.get("review_phase") != "pending"
                )
                or (
                    status["status"] != "awaiting_review"
                    and status["status"] in targets
                )
            )
            if reached or time.monotonic() >= deadline:
                return status
            time.sleep(min(0.25, max(0.01, deadline - time.monotonic())))

    def work_review_bundle(self, wid, actor=None):
        """Return the commit-bound review packet for the originating coding agent."""
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not root:
            raise ControllerError("work item not found")
        ext = self._owned(wid, actor) if actor is not None else self._external_row(wid)
        snapshot = json.loads(root["snapshot_json"] or "{}")
        plan = json.loads(root["plan_json"] or "{}")
        candidate_map = json.loads(root["candidate_commits"] or "{}")
        candidate = candidate_map.get(root["repo"], {})
        candidate_sha = candidate.get("commit")
        diff_text = ""
        diff_truncated = False
        if candidate.get("archive"):
            patch = self.store.resolve_path(candidate["archive"]) / "diff.patch"
            if patch.is_file():
                full_diff = patch.read_text(errors="replace")
                diff_truncated = len(full_diff) > 65536
                diff_text = full_diff[:65536]
        check_results = []
        for job in self.jobs(wid):
            if job["kind"] == "check" and job["status"] == "succeeded":
                att = self.store.one(
                    "SELECT result_json,inputs_json FROM attempts WHERE job_id=? AND status='succeeded'",
                    (job["id"],),
                )
                if (
                    att
                    and json.loads(att["inputs_json"]).get("candidate") == candidate_map
                ):
                    check_results.append(json.loads(att["result_json"]))
        external = self._external(wid, root)
        remediation_log = self.remediation_history(wid)
        pr_info = external.get("pr") or {}
        if not pr_info:
            pr_num = self._created_pr(wid, root["repo"])
            if pr_num:
                pr_info = {"number": pr_num, "url": ""}
        review_phase = external.get("review_phase")
        return {
            "work_item_id": wid,
            "status": root["status"],
            "ready_for_review": root["status"] == "awaiting_review"
            and review_phase != "pending",
            "execution_mode": snapshot.get("execution_mode")
            or (ext["execution_mode"] if ext else "factory"),
            "candidate_sha": candidate_sha,
            "base_sha": snapshot.get("base"),
            "pr_number": pr_info.get("number"),
            "pr_url": pr_info.get("url"),
            "approved_plan": plan.get("proposal", {}),
            "effective_routes": snapshot.get("effective_routes")
            or effective_routes(self.cfg, snapshot.get("route_overrides")),
            "diff": diff_text,
            "diff_truncated": diff_truncated,
            "check_results": check_results,
            "external_reviews": external,
            "review_phase": review_phase,
            "outstanding_reviewers": external.get("outstanding_reviewers", []),
            "remediation_log": remediation_log,
            "remediation_failed": any(
                entry["status"] == "failed" for entry in remediation_log
            ),
            "unresolved_items": external.get("unresolved_findings", []),
        }

    def work_feedback(self, wid, actor, findings):
        """Submit structured review findings from the main agent for a bounded remediation pass."""
        self._owned(wid, actor)
        if not isinstance(findings, list) or not findings:
            raise ControllerError("findings must be a non-empty list")
        normalized = []
        for idx, item in enumerate(findings):
            if isinstance(item, str) and item.strip():
                normalized.append(
                    {
                        "thread_id": f"feedback:{idx + 1}",
                        "author": actor,
                        "path": "",
                        "line": None,
                        "body": item.strip(),
                        "resolved": False,
                    }
                )
            elif isinstance(item, dict) and str(item.get("body") or "").strip():
                normalized.append(
                    {
                        "thread_id": str(
                            item.get("thread_id") or f"feedback:{idx + 1}"
                        ),
                        "author": actor,
                        "path": str(item.get("path") or ""),
                        "line": item.get("line"),
                        "body": str(item["body"]).strip(),
                        "resolved": False,
                    }
                )
            else:
                raise ControllerError(
                    "each finding must be a non-empty string or object with body"
                )
        self.trigger_remediation(wid, normalized, actor=actor)
        return self.work_status(wid, actor)

    @atomic
    def trigger_remediation(self, wid, findings, actor="controller"):
        """Schedule one bounded remediation pass + check for an awaiting_review root."""
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not self.cfg.remediation["enabled"]:
            raise ControllerError("remediation is disabled")
        if not root or root["status"] != "awaiting_review":
            raise ControllerError("remediation requires a root awaiting review")
        if not self._approval_current(root):
            raise ControllerError("approved inputs changed; cannot remediate")
        max_passes = self.cfg.remediation["max_passes"]
        existing_passes = self.store.query(
            "SELECT * FROM remediation_passes WHERE root_id=?", (wid,)
        )
        if len(existing_passes) >= max_passes:
            raise ControllerError(
                f"remediation pass limit ({max_passes}) reached for this root"
            )
        snapshot = json.loads(root["snapshot_json"])
        if datetime.fromisoformat(snapshot["deadline"]) <= datetime.now(UTC):
            raise ControllerError("root deadline expired")
        remaining_budget = (
            root["spending_ceiling_cents"]
            - root["spent_cents"]
            - root["reserved_cents"]
        )
        if remaining_budget <= 0:
            raise ControllerError("remaining root allowance cannot fund remediation")
        candidate_map = json.loads(root["candidate_commits"] or "{}")
        candidate_sha = candidate_map.get(root["repo"], {}).get("commit", "")
        if not candidate_sha:
            raise ControllerError("no candidate commit to remediate")
        pass_number = len(existing_passes) + 1
        pass_id = new_id("rem")
        version = root["plan_version"]
        rem_logical = f"remediate_{pass_number}"
        chk_logical = f"remediate_check_{pass_number}"
        rev_logical = f"remediate_review_{pass_number}"
        pos_row = self.store.one(
            "SELECT COALESCE(MAX(position), 0) p FROM jobs WHERE work_item_id=?", (wid,)
        )
        pos = (pos_row["p"] if pos_row else 0) + 1
        rem_route = selected_route(
            self.cfg, "remediator", snapshot.get("effective_routes")
        )
        rev_route = selected_route(
            self.cfg, "reviewer", snapshot.get("effective_routes")
        )
        rev_budget = min(
            50,
            max(0, remaining_budget),
            *([rev_route.max_cents] if rev_route and rev_route.max_cents else []),
        )
        if rev_budget <= 0 or remaining_budget <= rev_budget:
            raise ControllerError(
                "remaining root allowance cannot fund remediation and review"
            )
        rem_budget = min(
            200,
            max(1, remaining_budget - rev_budget)
            if remaining_budget > rev_budget
            else remaining_budget,
            *([rem_route.max_cents] if rem_route and rem_route.max_cents else []),
        )
        rem_spec = {
            "job_id": rem_logical,
            "kind": "remediate",
            "role": "remediator",
            "command_id": None,
            "repo": root["repo"],
            "depends_on": [],
            "budget_cents": rem_budget,
            "timeout_seconds": 1800,
            "manual_gate": False,
            "check_names": list(snapshot["source"]["checks"]),
            "repair": False,
            "remediation_pass_id": pass_id,
            "logical_id": rem_logical,
            "version": version,
        }
        chk_spec = {
            "job_id": chk_logical,
            "kind": "check",
            "role": None,
            "command_id": None,
            "repo": root["repo"],
            "depends_on": [rem_logical],
            "budget_cents": 0,
            "timeout_seconds": 300,
            "manual_gate": False,
            "check_names": list(snapshot["source"]["checks"]),
            "repair": False,
            "remediation_pass_id": pass_id,
            "logical_id": chk_logical,
            "version": version,
        }
        rev_spec = {
            "job_id": rev_logical,
            "kind": "review",
            "role": "reviewer",
            "command_id": None,
            "repo": root["repo"],
            "depends_on": [chk_logical],
            "budget_cents": rev_budget,
            "timeout_seconds": 600,
            "manual_gate": False,
            "check_names": list(snapshot["source"]["checks"]),
            "repair": False,
            "remediation_pass_id": pass_id,
            "logical_id": rev_logical,
            "version": version,
        }
        prior_jobs = {
            job["id"]: job["status"]
            for job in self.jobs(wid)
            if job["kind"] in {"check", "review"}
        }
        self.store.execute(
            """INSERT INTO jobs(id,work_item_id,kind,status,spec_json,depends_on,
            reserved_cents,plan_version,logical_id,position)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                f"{pos}_{rem_logical}_{wid}_v{version}",
                wid,
                "remediate",
                "ready",
                json.dumps(rem_spec),
                "[]",
                rem_budget,
                version,
                rem_logical,
                pos,
            ),
        )
        self.store.execute(
            """INSERT INTO jobs(id,work_item_id,kind,status,spec_json,depends_on,
            reserved_cents,plan_version,logical_id,position)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                f"{pos + 1}_{chk_logical}_{wid}_v{version}",
                wid,
                "check",
                "blocked",
                json.dumps(chk_spec),
                json.dumps([rem_logical]),
                0,
                version,
                chk_logical,
                pos + 1,
            ),
        )
        self.store.execute(
            """INSERT INTO jobs(id,work_item_id,kind,status,spec_json,depends_on,
            reserved_cents,plan_version,logical_id,position)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                f"{pos + 2}_{rev_logical}_{wid}_v{version}",
                wid,
                "review",
                "blocked",
                json.dumps(rev_spec),
                json.dumps([chk_logical]),
                rev_budget,
                version,
                rev_logical,
                pos + 2,
            ),
        )
        self.store.execute(
            """INSERT INTO remediation_passes(id,root_id,pass_number,candidate_sha,status,
            findings_json,prior_candidate_json,prior_jobs_json,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                pass_id,
                wid,
                pass_number,
                candidate_sha,
                "pending",
                json.dumps(findings),
                root["candidate_commits"],
                json.dumps(prior_jobs),
                now_iso(),
            ),
        )
        self.store.execute(
            "UPDATE work_items SET status='running',presentation_stage='Build' WHERE id=?",
            (wid,),
        )
        self.store.audit(
            actor,
            "remediation.start",
            {
                "root": wid,
                "pass_id": pass_id,
                "pass_number": pass_number,
                "candidate": candidate_sha,
                "finding_count": len(findings),
            },
        )
        self.reconcile_continuations()
        return pass_id

    def remediation_tick(self):
        """Poll PR reviews for awaiting_review roots and trigger bounded remediation."""
        cfg = self.cfg.remediation
        if not cfg["enabled"] or cfg["max_passes"] <= 0:
            return []
        triggered = []
        for root in self.store.query(
            "SELECT * FROM work_items WHERE status='awaiting_review'"
        ):
            wid = root["id"]
            if root["origin"].startswith("improvement:") or not self._external_row(wid):
                continue
            candidate_sha = (
                json.loads(root["candidate_commits"] or "{}")
                .get(root["repo"], {})
                .get("commit", "")
            )
            if not candidate_sha:
                continue
            timeout_marker = f"remediation:timeout:{wid}:{candidate_sha}"
            cap_marker = f"remediation:cap:{wid}:{candidate_sha}"
            if self.store.get_op(timeout_marker, "") or self.store.get_op(
                cap_marker, ""
            ):
                continue
            wait_key = f"remediation:wait_start:{wid}:{candidate_sha}"
            wait_started = self.store.get_op(wait_key, "")
            if not wait_started:
                wait_started = now_iso()
                self.store.set_op(wait_key, wait_started, "controller")
            timed_out = False
            if cfg["wait_timeout_seconds"] > 0:
                elapsed = (
                    datetime.now(UTC) - datetime.fromisoformat(wait_started)
                ).total_seconds()
                timed_out = elapsed >= cfg["wait_timeout_seconds"]
            pr_number = self._created_pr(wid, root["repo"])
            if not pr_number:
                if timed_out:
                    self.store.set_op(timeout_marker, "1", "controller")
                    self.store.audit(
                        "controller",
                        "remediation.wait_timeout",
                        {
                            "root": wid,
                            "candidate": candidate_sha,
                            "reason": "pull request unavailable before wait timeout",
                            "wait_timeout_seconds": cfg["wait_timeout_seconds"],
                        },
                    )
                continue
            recorded = self.store.one(
                "SELECT at FROM external_reviews WHERE root_id=? AND candidate=?",
                (wid, candidate_sha),
            )
            should_poll = True
            if recorded and not timed_out:
                age = (
                    datetime.now(UTC) - datetime.fromisoformat(recorded["at"])
                ).total_seconds()
                if age < cfg["poll_interval_seconds"]:
                    should_poll = False
            if should_poll:
                try:
                    external = self.read_pr_evidence(wid, pr_number, "controller")
                except ControllerError:
                    if timed_out:
                        self.store.set_op(timeout_marker, "1", "controller")
                        self.store.audit(
                            "controller",
                            "remediation.wait_timeout",
                            {
                                "root": wid,
                                "candidate": candidate_sha,
                                "reason": "pull request evidence unavailable before wait timeout",
                                "wait_timeout_seconds": cfg["wait_timeout_seconds"],
                            },
                        )
                    continue
            else:
                external = self._external(wid, root)
            outstanding = external.get("outstanding_reviewers", [])
            if outstanding and not timed_out:
                continue
            actionable = external.get("actionable_findings", [])
            if not actionable:
                if timed_out and outstanding:
                    self.store.set_op(timeout_marker, "1", "controller")
                    self.store.audit(
                        "controller",
                        "remediation.wait_timeout",
                        {
                            "root": wid,
                            "candidate": candidate_sha,
                            "outstanding_reviewers": outstanding,
                            "wait_timeout_seconds": cfg["wait_timeout_seconds"],
                        },
                    )
                continue
            passes = self.store.query(
                "SELECT id FROM remediation_passes WHERE root_id=?", (wid,)
            )
            if len(passes) >= cfg["max_passes"]:
                self.store.set_op(cap_marker, "1", "controller")
                self.store.audit(
                    "controller",
                    "remediation.cap_reached",
                    {
                        "root": wid,
                        "candidate": candidate_sha,
                        "passes": len(passes),
                    },
                )
                continue
            try:
                pass_id = self.trigger_remediation(wid, actionable, actor="controller")
                triggered.append({"root": wid, "pass_id": pass_id})
            except ControllerError:
                if timed_out:
                    self.store.set_op(timeout_marker, "1", "controller")
                    self.store.audit(
                        "controller",
                        "remediation.wait_timeout",
                        {
                            "root": wid,
                            "candidate": candidate_sha,
                            "wait_timeout_seconds": cfg["wait_timeout_seconds"],
                        },
                    )
                continue
        return triggered

    # ---- after review: the draft pull request --------------------------------------

    def _publish_candidate(self, root, branch, title, body, actor, marker):
        """Push the exact reviewed commit to a new branch and open a draft PR."""
        prev = self.store.get_op(marker, "")
        snapshot = json.loads(root["snapshot_json"])
        if snapshot["simulation"]:
            if prev:
                return None
            self.store.set_op(marker, "skipped: simulation", "controller")
            self.store.audit(
                actor,
                "publish.skipped",
                {"root": root["id"], "origin": root["origin"], "reason": "simulation"},
            )
            return {"root": root["id"], "published": "skipped: simulation"}
        candidate = json.loads(root["candidate_commits"])[root["repo"]]
        archive = self.store.resolve_path(candidate["archive"]) / "workspace"
        if prev:
            try:
                prev_info = json.loads(prev)
            except ValueError:
                return None
            if prev_info.get("head_sha") == candidate["commit"]:
                return None
            target_branch = prev_info.get("branch") or branch
            self.external_action(
                root["id"],
                "push_branch",
                {
                    "repo": root["repo"],
                    "branch": target_branch,
                    "head_sha": candidate["commit"],
                    "parent_sha": prev_info.get("head_sha"),
                    "source_path": str(archive),
                },
                actor,
            )
            prev_info["head_sha"] = candidate["commit"]
            self.store.set_op(marker, json.dumps(prev_info), "controller")
            return {
                "root": root["id"],
                "published": prev_info.get("url", ""),
                "updated": True,
            }
        self.external_action(
            root["id"],
            "push_branch",
            {
                "repo": root["repo"],
                "branch": branch,
                "head_sha": candidate["commit"],
                "source_path": str(archive),
            },
            actor,
        )
        result = self.external_action(
            root["id"],
            "create_pr",
            {
                "repo": root["repo"],
                "head": branch,
                # Pinned when the plan was approved: a later profile edit, or another
                # repository's setting, cannot redirect this pull request or its retries.
                "base": snapshot.get("target_branch") or "main",
                "head_sha": candidate["commit"],
                "title": title,
                "body": body.rstrip() + f"\n\nDark-Factory-Root: {root['id']}\n",
            },
            actor,
        )
        self.store.set_op(
            marker,
            json.dumps(
                {
                    **result["evidence"],
                    "branch": branch,
                    "head_sha": candidate["commit"],
                }
            ),
            "controller",
        )
        return {"root": root["id"], "published": result["evidence"].get("url", "")}

    def external_tick(self):
        """Open the draft PR for reviewed work an outside agent started."""
        published = []
        for root in self.store.query(
            "SELECT w.* FROM work_items w JOIN external_work e ON e.root_id=w.id "
            "WHERE w.status='awaiting_review'"
        ):
            candidate = json.loads(root["candidate_commits"])[root["repo"]]
            ext = self._external_row(root["id"])
            result = self._publish_candidate(
                root,
                f"dark-factory/work/{root['id'].removeprefix('wi_')}-{candidate['commit'][:8]}",
                root["title"],
                "Opened by Dark Factory after its build, test and independent review "
                f"of this exact commit. Contributor: {ext['actor']}. A person reviews "
                "and merges; nothing is installed automatically.",
                "controller",
                "work:published:" + root["id"],
            )
            if result:
                published.append(result)
        return published

    def _preserve_unique_work(self, wid, tree):
        """Keep edits that were never submitted before their checkout is removed."""
        last = self.store.one(
            "SELECT digest FROM external_submissions WHERE root_id=? ORDER BY seq DESC LIMIT 1",
            (wid,),
        )
        if last and last["digest"] == tree_fingerprint(tree):
            return None  # Everything in it was submitted, and is evidence.
        try:
            git(tree, "add", "-A")
            patch = git(tree, "diff", "--cached", "--binary", "HEAD")
        except Exception as exc:
            self.store.audit(
                "controller",
                "external.preserve_failed",
                {"root": wid, "error": str(exc)[:300]},
            )
            raise
        if not patch.strip():
            return None
        target = self.cfg.state_dir / RECOVERY_DIR
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{wid}-{int(time.time())}.patch"
        path.write_text(patch + "\n")
        self.store.audit(
            "controller",
            "external.preserved",
            {"root": wid, "path": str(path), "bytes": path.stat().st_size},
        )
        return path

    def cleanup_root_worktree(self, wid: str, reason: str = "pr_opened") -> int:
        """Remove a published root's checkout and no-longer-needed submissions."""
        from dark_factory.control.resources import tree_size

        freed = 0
        changed = False
        entry = self.cfg.state_dir / EXTERNAL_DIR / wid
        if entry.exists():
            try:
                self._preserve_unique_work(wid, entry)
            except Exception:
                return 0
            freed += tree_size(entry)
            shutil.rmtree(entry, ignore_errors=True)
            self.store.execute(
                "UPDATE external_work SET worktree=NULL WHERE root_id=?", (wid,)
            )
            changed = True

        sub_entry = self.cfg.state_dir / SUBMISSION_DIR / wid
        unconsumed = self.store.one(
            "SELECT 1 FROM external_submissions WHERE root_id=? AND consumed=0", (wid,)
        )
        if sub_entry.exists() and unconsumed is None:
            freed += tree_size(sub_entry)
            shutil.rmtree(sub_entry, ignore_errors=True)
            changed = True

        if changed:
            self.store.audit(
                "controller",
                "worktree.cleaned_on_pr",
                {"root": wid, "reason": reason, "bytes_freed": freed},
            )
        return freed

    def _pr_opened(self, wid):
        action = self.store.one(
            "SELECT 1 FROM pending_actions WHERE kind='create_pr' "
            "AND status='succeeded' AND json_extract(payload_json,'$.root')=?",
            (wid,),
        )
        return bool(
            action
            or self.store.get_op("work:published:" + wid, "")
            or self.store.get_op("improvement:published:" + wid, "")
        )

    def sweep_external_worktrees(self):
        """Worktrees and captured submissions of finished work are removed; unique
        unsubmitted edits are saved as a patch first. Returns bytes freed."""
        from dark_factory.control.resources import tree_size

        freed = 0
        base = self.cfg.state_dir / EXTERNAL_DIR
        if base.is_dir():
            for entry in sorted(base.iterdir()):
                root = self.store.one(
                    "SELECT status FROM work_items WHERE id=?", (entry.name,)
                )
                terminal = root is None or root["status"] in TERMINAL_ROOT
                pr_opened = not terminal and self._pr_opened(entry.name)
                if not terminal and not pr_opened:
                    continue
                if pr_opened:
                    freed += self.cleanup_root_worktree(entry.name, reason="pr_opened")
                    continue
                try:
                    self._preserve_unique_work(entry.name, entry)
                except Exception:
                    continue  # Could not save it: the checkout stays until it can be.
                freed += tree_size(entry)
                shutil.rmtree(entry, ignore_errors=True)
        submissions = self.cfg.state_dir / SUBMISSION_DIR
        if submissions.is_dir():
            for entry in sorted(submissions.iterdir()):
                root = self.store.one(
                    "SELECT status FROM work_items WHERE id=?", (entry.name,)
                )
                terminal = root is None or root["status"] in TERMINAL_ROOT
                pr_opened = not terminal and self._pr_opened(entry.name)
                if not terminal and not pr_opened:
                    continue
                unconsumed = self.store.one(
                    "SELECT 1 FROM external_submissions WHERE root_id=? AND consumed=0",
                    (entry.name,),
                )
                if pr_opened and unconsumed:
                    continue
                if terminal and unconsumed:
                    self._save_unconsumed(entry)
                freed += tree_size(entry)
                shutil.rmtree(entry, ignore_errors=True)
        days = self.cfg.disk["keep_finished_days"]
        recovery = self.cfg.state_dir / RECOVERY_DIR
        if recovery.is_dir():
            for pattern in ("*.patch", "*.tar.gz"):
                for item in recovery.glob(pattern):
                    if time.time() - item.stat().st_mtime > days * 86400:
                        freed += item.stat().st_size
                        item.unlink()
        return freed

    def _save_unconsumed(self, directory):
        """A submission nobody built is unique work too: keep it as a tarball."""
        import tarfile

        target = self.cfg.state_dir / RECOVERY_DIR
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"{directory.name}-submitted-{int(time.time())}.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            archive.add(directory, arcname=directory.name)
        self.store.audit(
            "controller",
            "external.preserved",
            {"root": directory.name, "path": str(path), "bytes": path.stat().st_size},
        )
