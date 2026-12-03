"""Intake, proposals and the human approval decisions on them."""

from __future__ import annotations

import json
import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from dark_factory.adapters.git.local import clone, fixture, git, pin
from dark_factory.control.base import ControllerCore, ControllerError, _digest, atomic
from dark_factory.control.graph import default_bootstrap_graph, validate_graph
from dark_factory.execution.policy import (
    effective_routes,
    permitted_routes_by_role,
    validate_route_overrides,
)
from dark_factory.models import (
    ACTIVE_ATTEMPT,
    PlanGraph,
    sql_set,
)
from dark_factory.pipeline import (
    PIPELINE_PATH,
    Pipeline,
    PipelineError,
    read_pipeline,
    read_rubrics,
    unprotected_steps,
)
from dark_factory.runners import RunnerError, check_pipeline_grants
from dark_factory.store import new_id, now_iso


class PlanningMixin(ControllerCore):
    """Select complete roots, plan them and record human decisions."""

    def _discovery_items(self, items: Any) -> list[dict[str, Any]]:
        """Validate the tracker-to-operator presentation contract.

        Provider identifiers stay opaque. Repository and display-number fields
        are separate normalized values so clients never need to parse them.
        """

        if not isinstance(items, list) or len(items) > 50:
            raise ControllerError("tracking returned an invalid candidate list")
        seen_external: set[str] = set()
        seen_display: set[tuple[str, int]] = set()
        for item in items:
            if not isinstance(item, dict):
                raise ControllerError("tracking candidate must be an object")
            external_id = item.get("external_id")
            repo = item.get("repo")
            number = item.get("number")
            parent_id = item.get("parent_id")
            child_count = item.get("required_child_count")
            if not isinstance(external_id, str) or not external_id:
                raise ControllerError(
                    "tracking candidate needs a provider-qualified external_id"
                )
            if repo not in self.cfg.repositories:
                raise ControllerError("tracking candidate repository is not configured")
            if type(number) is not int or number <= 0:
                raise ControllerError("tracking candidate needs a positive number")
            if not isinstance(item.get("title"), str) or not isinstance(
                item.get("url"), str
            ):
                raise ControllerError("tracking candidate needs string title and url")
            if type(item.get("is_root")) is not bool:
                raise ControllerError("tracking candidate needs an explicit root flag")
            if parent_id is not None and (
                not isinstance(parent_id, str) or not parent_id
            ):
                raise ControllerError(
                    "tracking candidate parent_id must be opaque text"
                )
            if item["is_root"] != (parent_id is None):
                raise ControllerError(
                    "tracking candidate root relationship is inconsistent"
                )
            if type(child_count) is not int or child_count < 0:
                raise ControllerError(
                    "tracking candidate needs a non-negative required_child_count"
                )
            if item.get("project") is not None and not isinstance(
                item["project"], dict
            ):
                raise ControllerError("tracking candidate project must be an object")
            display = (repo, number)
            if external_id in seen_external or display in seen_display:
                raise ControllerError("tracking returned duplicate candidates")
            seen_external.add(external_id)
            seen_display.add(display)
        return items

    def discover_issues(self) -> dict[str, Any]:
        """Read bounded tracker candidates without selecting or mutating them."""
        label = self.cfg.labels.get("selected")
        if not label:
            raise ControllerError("selected tracker label is not configured")
        cmd = self.cfg.commands["tracking"]
        result = self.runner.run_json(
            cmd.command,
            "list_candidate_issues",
            {"repositories": self.cfg.repositories, "label": label, "limit": 50},
            new_id("req"),
            cmd.timeout_seconds,
        )
        if not result["ok"]:
            raise ControllerError(result.get("error", "tracking returned no items"))
        items = self._discovery_items(result.get("items"))
        return {"items": items, "evidence": result["evidence"]}

    def intake_issues(
        self, issues: list[dict[str, Any]], actor="operator"
    ) -> list[str]:
        cmd = self.cfg.commands["tracking"]
        result = self.runner.run_json(
            cmd.command,
            "list_selected_issues",
            {"issues": issues},
            new_id("req"),
            cmd.timeout_seconds,
        )
        if not result["ok"] or not isinstance(result.get("items"), list):
            raise ControllerError(result.get("error", "tracking returned no items"))
        # Caller-supplied issue fields are labeled fixtures; they cannot establish
        # root scope when any route can spend or produce live evidence.
        fixtures = {
            observation.get("external_id")
            for observation in result.get("evidence", {}).get("observations", [])
            if isinstance(observation, dict)
            and observation.get("source") == "provided-fixture"
        }
        simulation_only = all(
            route.evidence_kind == "simulation" for route in self.cfg.routes.values()
        )
        ids = []
        with self.store.transaction():
            for item in result["items"]:
                if (
                    "parent_id" not in item
                    or item.get("parent_id") is not None
                    or item.get("is_root") is not True
                ):
                    raise ControllerError(
                        "select the root outcome, not a child issue; "
                        f"parent: {item.get('parent_id') or 'resolve in the tracker'}"
                    )
                child_count = item.get("required_child_count")
                if type(child_count) is not int or child_count < 0:
                    raise ControllerError(
                        "tracking result needs a non-negative required_child_count"
                    )
                if child_count:
                    raise ControllerError(
                        "bootstrap cannot execute roots with required child issues; "
                        "preserve the complete root for child-graph execution, do not select a child instead"
                    )
                if item.get("repo") not in self.cfg.repositories:
                    raise ControllerError("intake repository is not configured")
                if (
                    not isinstance(item.get("external_id"), str)
                    or not item["external_id"]
                ):
                    raise ControllerError(
                        "tracking result needs a provider-qualified external_id"
                    )
                if item["external_id"] in fixtures and not simulation_only:
                    raise ControllerError(
                        "provided issue fixtures cannot establish root scope for live "
                        "routes; select the issue by repository and number"
                    )
                existing = self.store.one(
                    "SELECT id FROM work_items WHERE external_id=?",
                    (item["external_id"],),
                )
                if existing:
                    ids.append(existing["id"])
                    continue
                wid = new_id("wi")
                self.store.execute(
                    """INSERT INTO work_items
                    (id,external_id,url,title,body,parent_id,repo,status,is_root,iteration,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        wid,
                        item["external_id"],
                        item.get("url", ""),
                        item.get("title", ""),
                        item.get("body", ""),
                        item.get("parent_id"),
                        item["repo"],
                        "selected",
                        int(item.get("is_root", True)),
                        item.get("iteration"),
                        now_iso(),
                    ),
                )
                ids.append(wid)
            self.store.audit(
                actor, "intake", {"ids": ids, "evidence": result.get("evidence", {})}
            )
        return ids

    def _require_root_scope(self, row):
        if row["parent_id"] is not None or row["is_root"] != 1:
            raise ControllerError("select the root outcome, not a child issue")
        if self.store.one(
            "SELECT id FROM work_items WHERE parent_id IN (?,?) LIMIT 1",
            (row["id"], row["external_id"]),
        ):
            raise ControllerError(
                "bootstrap cannot execute roots with required child issues; preserve the complete root"
            )

    def _pin_pipeline(self, source):
        """The repository's pipeline as its main branch has it now, or None."""
        try:
            pipeline, commit = read_pipeline(
                Path(source["path"]), source.get("pipeline_ref", "main")
            )
        except PipelineError as exc:
            if "unknown revision" in str(exc) or "Needed a single revision" in str(exc):
                return None  # No such branch: this repository has no pipeline yet.
            raise ControllerError(
                f"the repository's pipeline is invalid: {exc}"
            ) from exc
        if pipeline is None:
            return None
        try:
            check_pipeline_grants(pipeline, self.cfg.runners)
            hosted = [
                n
                for n, s in pipeline.change.items()
                if s.applicable and self.cfg.runners[s.runner]["kind"] != "local"
            ]
            if hosted:
                raise RunnerError(
                    f"change stages {hosted} name a hosted runner; the candidate is "
                    "not on the code host yet, so change stages run on local runners"
                )
        except RunnerError as exc:
            raise ControllerError(str(exc)) from exc
        return {**pipeline.to_dict(), "commit": commit}

    @atomic
    def start_planning(self, work_item_id: str, actor="operator") -> PlanGraph:

        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row:
            raise ControllerError("work item not found")
        self._require_root_scope(row)
        if self.store.one(
            "SELECT a.id FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.work_item_id=? "
            f"AND a.status IN {sql_set(ACTIVE_ATTEMPT)}",
            (work_item_id,),
        ):
            raise ControllerError("stop active attempts before replanning")
        if row["status"] not in {
            "selected",
            "failed",
            "rejected",
            "cancelled",
            "awaiting_approval",
            "interrupted",
        }:
            raise ControllerError("work item is not eligible for a new proposal")
        if row["reserved_cents"]:
            raise ControllerError(
                "reconcile outstanding reservations before replanning"
            )
        source = self.cfg.sources.get(row["repo"])
        fixture_source = False
        simulation = any(
            route.evidence_kind == "simulation" for route in self.cfg.routes.values()
        )
        if source is None:
            if not simulation:
                raise ControllerError("source repository configuration required")
            source = fixture(self.cfg.state_dir)
            fixture_source = True
        improving = row["origin"].startswith("improvement:")
        if improving:
            source = self.improvement_scope(source, fixture_source)
        pipeline = self._pin_pipeline(source)
        if pipeline:
            # The pipeline file is part of what judges a change, so a change cannot edit it.
            source = {
                **source,
                "protected_paths": list(
                    dict.fromkeys([*source.get("protected_paths", []), PIPELINE_PATH])
                ),
            }
        version = row["plan_version"] + 1
        base = pin(Path(source["path"]), source["revision"])
        rubrics = read_rubrics(Path(source["path"]), base)
        if pipeline:
            tracked = set(
                git(
                    Path(source["path"]), "ls-tree", "-r", "--name-only", base
                ).splitlines()
            )
            loose = unprotected_steps(
                Pipeline.from_dict(pipeline).change, source["protected_paths"], tracked
            )
            if loose:
                raise ControllerError(
                    "pipeline steps run repository files that are not protected paths: "
                    + ", ".join(loose)
                )
        inputs = self.cfg.state_dir / "inputs" / work_item_id / str(version)
        # The version only advances on success, so a directory already here is the
        # remains of a failed earlier attempt; it is never referenced by any record.
        shutil.rmtree(inputs, ignore_errors=True)
        inputs.mkdir(parents=True)
        try:
            clone(Path(source["path"]), inputs / "repo", base)
        except BaseException:
            shutil.rmtree(inputs, ignore_errors=True)
            raise
        bindings = self._bindings()
        if simulation and source["checks"] == ["fixture-check"]:
            bindings["fixture-check"] = {
                "argv": [sys.executable, "verify.py"],
                "files": {},
                "timeout_seconds": 30,
            }
        ceiling = self.cfg.budgets["root_cents"]
        if improving:
            ceiling = min(ceiling, self.cfg.improvement["budget_cents"])
        plan_step_budget = (
            min(150, self.cfg.budgets["planning_cents"] // 2)
            if not simulation and self.cfg.budgets["planning_cents"] >= 300
            else 50
        )
        review_step_budget = (
            min(150, ceiling // 8) if not simulation and ceiling >= 1200 else 50
        )
        graph = default_bootstrap_graph(
            work_item_id,
            row["repo"],
            ceiling,
            list(self.cfg.routes),
            self.cfg.max_repairs,
            plan_budget_cents=plan_step_budget,
            review_budget_cents=review_step_budget,
        )
        for job in graph.jobs:
            if job.kind == "implement":
                job.check_names = list(source["checks"])
            if job.kind == "check":
                job.check_names = list(source["checks"])
        validate_graph(graph, self.cfg)
        ext = self.store.one(
            "SELECT execution_mode,requested_routes_json FROM external_work WHERE root_id=?",
            (work_item_id,),
        )
        requested_routes = (
            json.loads(ext["requested_routes_json"] or "{}") if ext else {}
        )
        route_overrides = validate_route_overrides(self.cfg, requested_routes)
        eff_routes = effective_routes(self.cfg, route_overrides)
        execution_mode = ext["execution_mode"] if ext else "factory"
        snapshot = {
            "revision_feedback": [
                {
                    "at": event["at"],
                    "actor": event["actor"],
                    "decision": json.loads(event["payload_json"]),
                }
                for event in self.store.query(
                    "SELECT * FROM audit WHERE action='reject' AND json_extract(payload_json,'$.work_item_id')=? ORDER BY at,rowid",
                    (work_item_id,),
                )
            ]
            + [
                {
                    "at": event["at"],
                    "actor": event["actor"],
                    "answer": json.loads(event["payload_json"]).get("answer", ""),
                }
                for event in self.store.query(
                    "SELECT * FROM audit WHERE action='operator.answer' AND json_extract(payload_json,'$.work_item_id')=? ORDER BY at,rowid",
                    (work_item_id,),
                )
            ]
            + [
                {"attempt": attempt["id"], "findings": attempt["error"]}
                for attempt in self.store.query(
                    "SELECT a.id,a.error FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.work_item_id=? AND j.kind IN ('critique','review') AND a.status='failed' ORDER BY a.started_at,a.rowid",
                    (work_item_id,),
                )
            ],
            "source": dict(source),
            # The branch a pull request for this work targets, fixed with the approved
            # base commit: an improvement root uses the improvement table's branch,
            # anything else the repository's own `target_branch`.
            "target_branch": (
                self.cfg.improvement["base_branch"]
                if improving
                else source.get("target_branch", "main")
            ),
            "pipeline": pipeline,
            "base": base,
            "input_repo": str(inputs / "repo"),
            "bindings": bindings,
            "policy": self._policy(row["repo"]),
            "rubrics": rubrics,
            "simulation": simulation,
            "manual_acceptance": source.get("manual_acceptance", []),
            "external_acceptance": source.get("external_acceptance", []),
            "route_overrides": route_overrides,
            "effective_routes": eff_routes,
            "execution_mode": execution_mode,
            "remediation": {
                "enabled": self.cfg.remediation["enabled"],
                "max_passes": self.cfg.remediation["max_passes"],
                "wait_timeout_seconds": self.cfg.remediation["wait_timeout_seconds"],
                "poll_interval_seconds": self.cfg.remediation["poll_interval_seconds"],
                "required_reviewers": list(self.cfg.remediation["required_reviewers"]),
                "default_route": self.cfg.remediation.get("default_route"),
            },
            "deadline": (
                datetime.now(UTC) + timedelta(seconds=self.cfg.max_seconds)
            ).isoformat(),
        }
        self.store.execute(
            "UPDATE interruptions SET outcome='superseded',actor=?,decided_at=? "
            "WHERE root_id=? AND outcome IN ('pending','asked')",
            (actor, now_iso(), work_item_id),
        )
        self.store.execute(
            "UPDATE jobs SET status='superseded' WHERE work_item_id=? AND status IN ('blocked','ready','standby','interrupted')",
            (work_item_id,),
        )
        for index, spec in enumerate(graph.jobs):
            self.store.execute(
                """INSERT INTO jobs(id,work_item_id,kind,status,spec_json,depends_on,
                reserved_cents,plan_version,logical_id,position)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    f"{index}_{spec.job_id}_{work_item_id}_v{version}",
                    work_item_id,
                    spec.kind,
                    "standby"
                    if spec.repair
                    else "ready"
                    if spec.kind in {"plan", "critique"}
                    else "blocked",
                    json.dumps(
                        {**vars(spec), "logical_id": spec.job_id, "version": version}
                    ),
                    json.dumps(spec.depends_on),
                    spec.budget_cents,
                    version,
                    spec.job_id,
                    index,
                ),
            )
        packet = {
            "kind": "plan",
            "simulation": simulation,
            "selected_work": {"title": row["title"], "body": row["body"]},
            "repos": [row["repo"]],
            "base_commit": base,
            "acceptance": graph.acceptance,
            "spending_ceiling_cents": ceiling,
            "permitted_routes": list(self.cfg.routes),
            "permitted_routes_by_role": permitted_routes_by_role(self.cfg),
            "route_overrides": route_overrides,
            "effective_routes": eff_routes,
            "execution_mode": execution_mode,
            "remediation": {
                "enabled": self.cfg.remediation["enabled"],
                "max_passes": self.cfg.remediation["max_passes"],
                "required_reviewers": list(self.cfg.remediation["required_reviewers"]),
            },
            "commands": bindings,
            "allowed_paths": source["allowed_paths"],
            "protected_paths": source.get("protected_paths", []),
            "manual_acceptance": snapshot["manual_acceptance"],
            "external_acceptance": snapshot["external_acceptance"],
            "repair_policy": {
                "max_repairs": self.cfg.max_repairs,
                "max_automatic_resumes": self.cfg.max_resumes,
                "shared_scope_budget_deadline": True,
            },
            "decision": "Review the plan and critique, then approve this exact proposal.",
        }
        self.store.execute(
            """UPDATE work_items SET status='planning',plan_version=?,spending_ceiling_cents=?,
            snapshot_json=?,plan_json=?,packet_json=?,critique_json=NULL,approved_digest=NULL,approved_by=NULL,
            approved_at=NULL,candidate_commits='{}',presentation_stage='Plan' WHERE id=?""",
            (
                version,
                ceiling,
                json.dumps(snapshot),
                json.dumps(packet),
                json.dumps(packet),
                work_item_id,
            ),
        )
        self.store.execute(
            "INSERT INTO proposals(root_id,version,payload_json) VALUES (?,?,?)",
            (work_item_id, version, json.dumps(packet)),
        )
        self.store.audit(
            actor,
            "plan.start",
            {"work_item_id": work_item_id, "version": version, "base": base},
        )
        return graph

    @atomic
    def answer(
        self, work_item_id: str, message: str, actor: str = "operator"
    ) -> dict[str, Any]:
        """Record a human answer to a planner question and immediately replan."""
        if not isinstance(message, str) or not message.strip():
            raise ControllerError("an answer message is required")
        text = message.strip()[:8000]
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row:
            raise ControllerError("work item not found")
        self._require_root_scope(row)
        if row["status"] not in {
            "interrupted",
            "awaiting_approval",
            "failed",
            "rejected",
            "cancelled",
        }:
            raise ControllerError(
                f"cannot answer while work is {row['status'].replace('_', ' ')}"
            )
        if self.store.one(
            "SELECT a.id FROM attempts a JOIN jobs j ON a.job_id=j.id WHERE j.work_item_id=? "
            f"AND a.status IN {sql_set(ACTIVE_ATTEMPT)}",
            (work_item_id,),
        ):
            raise ControllerError("stop active attempts before answering")
        self._require_human(actor, row)
        self.store.audit(
            actor,
            "operator.answer",
            {"work_item_id": work_item_id, "answer": text},
        )
        graph = self.start_planning(work_item_id, actor)
        self.reconcile_continuations()
        updated = self.store.one(
            "SELECT plan_version, status FROM work_items WHERE id=?",
            (work_item_id,),
        )
        assert updated is not None
        return {
            "work_item_id": work_item_id,
            "status": updated["status"],
            "plan_version": updated["plan_version"],
            "jobs": [job.job_id for job in graph.jobs],
        }

    @atomic
    def approve(self, work_item_id, actor, route_overrides=None):
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row or row["status"] != "awaiting_approval":
            raise ControllerError("cannot approve before planning and critique succeed")
        self._require_root_scope(row)
        self._require_human(actor, row)
        if route_overrides is not None:
            if not isinstance(route_overrides, dict):
                raise ControllerError("route_overrides must be a JSON object")
            for completed_role in ("planner", "critic"):
                if completed_role in route_overrides:
                    raise ControllerError(
                        f"{completed_role} route cannot be overridden at approval after that stage has run"
                    )
            snapshot = json.loads(row["snapshot_json"])
            merged_overrides = {
                **(snapshot.get("route_overrides") or {}),
                **route_overrides,
            }
            clean = validate_route_overrides(self.cfg, merged_overrides)
            eff = effective_routes(self.cfg, clean)
            snapshot["route_overrides"] = clean
            snapshot["effective_routes"] = eff
            plan = json.loads(row["plan_json"])
            plan["route_overrides"] = clean
            plan["effective_routes"] = eff
            packet = json.loads(row["packet_json"])
            packet["route_overrides"] = clean
            packet["effective_routes"] = eff
            self.store.execute(
                "UPDATE work_items SET snapshot_json=?,plan_json=?,packet_json=? WHERE id=?",
                (
                    json.dumps(snapshot),
                    json.dumps(plan),
                    json.dumps(packet),
                    work_item_id,
                ),
            )
            row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        self._approve(row, actor)

    @atomic
    def approve_standing(self, work_item_id):
        """Approval by the operator's standing improvement policy, never by a model.

        Only a root the improvement loop created may use it, and only through the
        same checks a person's approval passes. The profile digest in force is
        recorded with the decision; changing the profile invalidates it.
        """
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row or row["status"] != "awaiting_approval":
            raise ControllerError("cannot approve before planning and critique succeed")
        if not row["origin"].startswith("improvement:"):
            raise ControllerError("a standing policy covers improvement roots only")
        if not self.cfg.improvement["enabled"]:
            raise ControllerError("the improvement policy is disabled")
        self._require_root_scope(row)
        self._approve(row, "policy:improvement", standing=True)

    def _approve(self, row, actor, standing=False):
        work_item_id = row["id"]
        if any(
            j["status"] != "succeeded"
            for j in self.jobs(work_item_id)
            if j["kind"] in {"plan", "critique"}
        ):
            raise ControllerError("planning and critique must succeed before approval")
        if not json.loads(row["critique_json"])["passed"]:
            raise ControllerError("blocking critique requires a new proposal")
        snapshot = json.loads(row["snapshot_json"])
        if snapshot["policy"] != self._policy(row["repo"]):
            raise ControllerError("planning inputs changed; replan before approval")
        if snapshot["source"].get("require_live_evidence") and snapshot["simulation"]:
            raise ControllerError(
                "live evidence required; simulation cannot qualify this outcome"
            )
        payload = self._approval_payload(work_item_id)
        digest = _digest(payload)
        self.store.execute(
            "UPDATE work_items SET status='approved',approved_digest=?,approved_by=?,approved_at=? WHERE id=?",
            (digest, actor, now_iso(), work_item_id),
        )
        self.store.execute(
            "UPDATE proposals SET payload_json=?,approved_digest=?,actor=?,approved_at=? WHERE root_id=? AND version=?",
            (
                json.dumps(payload),
                digest,
                actor,
                now_iso(),
                work_item_id,
                row["plan_version"],
            ),
        )
        for job in self.jobs(work_item_id):
            if job["status"] == "blocked":
                self.store.execute(
                    "UPDATE jobs SET status='ready' WHERE id=?", (job["id"],)
                )
        self.store.audit(
            actor,
            "approve",
            {
                "work_item_id": work_item_id,
                "digest": digest,
                **({"standing_policy_profile": self.cfg.digest} if standing else {}),
            },
        )
        self.reconcile_continuations()
        return digest

    @atomic
    def reject(self, work_item_id, actor, reason):
        row = self.store.one("SELECT * FROM work_items WHERE id=?", (work_item_id,))
        if not row or row["status"] not in {"awaiting_approval", "awaiting_review"}:
            raise ControllerError(
                "only a pending proposal or reviewed candidate can be rejected"
            )
        self._require_human(actor, row)
        if not isinstance(reason, str) or not reason.strip():
            raise ControllerError("rejection reason is required")
        self.store.execute(
            "UPDATE work_items SET status='rejected' WHERE id=?", (work_item_id,)
        )
        self.store.audit(
            actor, "reject", {"work_item_id": work_item_id, "reason": reason}
        )
        if row["status"] == "awaiting_review":
            self._packet(work_item_id, reason)
        self.reconcile_continuations()

    def _require_human(self, actor, row):
        if not isinstance(actor, str) or not actor.strip() or actor != actor.strip():
            raise ControllerError("named human identity is required")
        if actor.lower().startswith(
            ("agent", "worker", "model", "contributor:", "policy:")
        ) or self.store.one("SELECT id FROM workers WHERE id=?", (actor,)):
            raise ControllerError("worker identities cannot make human decisions")
        humans = self.cfg.humans
        simulation = json.loads(row["snapshot_json"] or "{}").get("simulation", False)
        if (humans or not simulation) and actor not in humans:
            raise ControllerError(
                "human identity is not configured in operators.humans"
            )

    def proposal(self, wid, version=None):
        if version is None:
            root = self.store.one(
                "SELECT plan_version FROM work_items WHERE id=?", (wid,)
            )
            if not root:
                raise ControllerError("work item not found")
            version = root["plan_version"]
        row = self.store.one(
            "SELECT payload_json FROM proposals WHERE root_id=? AND version=?",
            (wid, version),
        )
        if not row:
            raise ControllerError("proposal version not found")
        return json.loads(row["payload_json"])

    def handoff(self, wid: str, version: int | None = None) -> dict[str, Any]:
        """Render a clean, trusting Markdown handoff prompt from a planned work item."""
        root = self.store.one("SELECT * FROM work_items WHERE id=?", (wid,))
        if not root:
            raise ControllerError("work item not found")
        target_version = root["plan_version"] if version is None else version
        plan_doc: dict[str, Any]
        if (
            target_version
            and target_version == root["plan_version"]
            and root["plan_json"]
        ):
            plan_doc = json.loads(root["plan_json"])
        else:
            plan_doc = self.proposal(wid, target_version)
        proposal = plan_doc.get("proposal") or {}
        if not proposal:
            raise ControllerError("no plan proposal is available yet for handoff")

        lines: list[str] = [
            f"# Handoff: {root['title']}",
            "",
            f"- **Repository:** `{root['repo']}`",
            f"- **Base commit:** `{plan_doc.get('base_commit') or 'main'}`",
        ]
        allowed = plan_doc.get("allowed_paths") or []
        protected = plan_doc.get("protected_paths") or []
        if allowed:
            lines.append(
                "- **Editable paths:** " + ", ".join(f"`{p}`" for p in allowed)
            )
        if protected:
            lines.append(
                "- **Protected paths (do not edit):** "
                + ", ".join(f"`{p}`" for p in protected)
            )
        lines.append("")

        if proposal.get("why"):
            lines.extend(["## Why", "", str(proposal["why"]).strip(), ""])
        if proposal.get("what"):
            lines.extend(["## What to build", "", str(proposal["what"]).strip(), ""])

        tasks = proposal.get("tasks") or []
        if tasks:
            lines.append("## Tasks")
            lines.append("")
            for idx, task in enumerate(tasks, 1):
                if isinstance(task, dict):
                    desc = str(task.get("description") or "").strip()
                    checks = task.get("checks") or []
                    suffix = f" (checks: {', '.join(checks)})" if checks else ""
                    lines.append(f"{idx}. {desc}{suffix}")
                else:
                    lines.append(f"{idx}. {task}")
            lines.append("")

        acceptance = proposal.get("acceptance") or []
        if acceptance:
            lines.append("## Acceptance criteria")
            lines.append("")
            for item in acceptance:
                if isinstance(item, dict):
                    cid = item.get("id", "")
                    desc = str(item.get("description") or "").strip()
                    lines.append(f"- **{cid}**: {desc}")
                else:
                    lines.append(f"- {item}")
            lines.append("")

        assumptions = proposal.get("assumptions") or []
        if assumptions:
            lines.append("## Assumptions")
            lines.append("")
            for item in assumptions:
                lines.append(f"- {str(item).strip()}")
            lines.append("")

        tests = proposal.get("test_instructions") or []
        if tests:
            lines.append("## How to verify")
            lines.append("")
            for item in tests:
                lines.append(f"- {str(item).strip()}")
            lines.append("")

        lines.extend(
            [
                "## Working style",
                "",
                "You are a trusted, capable engineer. Use good judgment on local design details within the editable paths above.",
                "",
                "Before finishing:",
                "- Do a quick simplification pass over your diff for net-less-code wins (avoid overdefensive internal checks, one-time-use helpers, and redundant tests; keep boundary checks and required tests).",
                "- Check public names and inline documentation so they are idiomatic, readable, and free of jargon.",
                "- Organize verified work into incremental, reviewable commits on top of the base commit. Give each commit a descriptive title and a short plain-English bulleted executive summary at the top.",
                "",
            ]
        )
        markdown = "\n".join(lines).rstrip() + "\n"
        return {
            "work_item_id": wid,
            "repo": root["repo"],
            "title": root["title"],
            "plan_version": target_version,
            "status": root["status"],
            "markdown": markdown,
        }
