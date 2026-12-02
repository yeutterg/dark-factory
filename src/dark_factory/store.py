"""SQLite store for execution state."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_items (
  id TEXT PRIMARY KEY,
  external_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  parent_id TEXT,
  repo TEXT,
  status TEXT NOT NULL,
  is_root INTEGER NOT NULL,
  iteration TEXT,
  plan_version INTEGER NOT NULL DEFAULT 0,
  approved_digest TEXT,
  approved_by TEXT,
  approved_at TEXT,
  spending_ceiling_cents INTEGER NOT NULL DEFAULT 0,
  reserved_cents INTEGER NOT NULL DEFAULT 0,
  spent_cents INTEGER NOT NULL DEFAULT 0,
  candidate_commits TEXT NOT NULL DEFAULT '{}',
  presentation_stage TEXT NOT NULL DEFAULT 'Plan',
  plan_json TEXT,
  critique_json TEXT,
  packet_json TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  work_item_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  spec_json TEXT NOT NULL,
  depends_on TEXT NOT NULL,
  lease_until TEXT,
  worker_id TEXT,
  reserved_cents INTEGER NOT NULL DEFAULT 0,
  FOREIGN KEY (work_item_id) REFERENCES work_items(id)
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  worker_id TEXT,
  status TEXT NOT NULL,
  workspace TEXT,
  route_id TEXT,
  started_at TEXT,
  ended_at TEXT,
  cost_cents INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  config_hash TEXT,
  prompt_hash TEXT,
  archive_path TEXT,
  FOREIGN KEY (job_id) REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS evidence (
  id TEXT PRIMARY KEY,
  attempt_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  path TEXT,
  digest TEXT,
  payload_json TEXT NOT NULL,
  inputs_json TEXT NOT NULL,
  FOREIGN KEY (attempt_id) REFERENCES attempts(id)
);
CREATE TABLE IF NOT EXISTS workers (
  id TEXT PRIMARY KEY,
  capabilities TEXT NOT NULL,
  last_heartbeat TEXT,
  busy INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS costs (
  id TEXT PRIMARY KEY,
  root_id TEXT NOT NULL,
  attempt_id TEXT,
  source TEXT NOT NULL,
  amount_cents INTEGER,
  currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_actions (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  idempotency_key TEXT NOT NULL UNIQUE,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  actor TEXT NOT NULL,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_revisions (
  digest TEXT PRIMARY KEY,
  body TEXT NOT NULL,
  valid INTEGER NOT NULL,
  loaded_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# State schema version. Each version above MIN_SCHEMA_VERSION has one step in
# MIGRATIONS, run in order inside a transaction; a step must be safe to repeat.
# Version 5 unifies release/worker execution state. Version 6 adds deterministic
# metrics and offline evaluation history. The idempotent schema below creates
# the same shape for both new and upgraded stores.
SCHEMA_VERSION = 7
MIN_SCHEMA_VERSION = 2
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {
    3: lambda conn: None,
    4: lambda conn: None,
    5: lambda conn: None,
    6: lambda conn: None,
    7: lambda conn: None,
}

_OWNERS: dict[str, tuple[int, Any, int]] = {}
_OWNER_LOCK = threading.Lock()


class Store:
    def __init__(self, state_dir: Path) -> None:
        self._lock = threading.RLock()
        self._transaction_depth = 0
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._owner_key = str(self.state_dir.resolve())
        with _OWNER_LOCK:
            existing = _OWNERS.get(self._owner_key)
            if existing and existing[0] == os.getpid():
                _OWNERS[self._owner_key] = (existing[0], existing[1], existing[2] + 1)
            else:
                lock = (self.state_dir / "controller.lock").open("a+")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    lock.close()
                    raise RuntimeError(
                        "state directory already has a controller owner"
                    ) from None
                _OWNERS[self._owner_key] = (os.getpid(), lock, 1)
        (self.state_dir / "artifacts").mkdir(exist_ok=True)
        (self.state_dir / "archives").mkdir(exist_ok=True)
        self.db_path = self.state_dir / "factory.sqlite"
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        # Durability and concurrency: WAL lets readers proceed during a write,
        # FULL syncs every commit, and a busy timeout waits instead of failing.
        try:
            self.conn.execute("PRAGMA journal_mode = WAL")
            self.conn.execute("PRAGMA synchronous = FULL")
            self.conn.execute("PRAGMA busy_timeout = 30000")
            intact = self.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except sqlite3.DatabaseError:
            intact = False
        if not intact:
            self.close()
            raise RuntimeError(
                "state database failed its integrity check; restore from a backup"
            )
        existing_tables = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "meta" in existing_tables:
            version = self.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            if version and not version[0].isdigit():
                self.close()
                raise RuntimeError("state schema version is unreadable")
            if version and int(version[0]) > SCHEMA_VERSION:
                self.close()
                raise RuntimeError(
                    "state was written by a newer controller; run that version or "
                    "restore a backup"
                )
            if version and int(version[0]) < MIN_SCHEMA_VERSION:
                self.close()
                raise RuntimeError(
                    "incompatible state schema; restore with its pinned controller version"
                )
        if "work_items" in existing_tables:
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(work_items)")}
            if (
                "snapshot_json" not in columns
                and self.conn.execute("SELECT 1 FROM work_items LIMIT 1").fetchone()
            ):
                self.close()
                raise RuntimeError(
                    "legacy scaffold state has no pinned inputs; preserve it and use a new bootstrap state directory"
                )
        self.conn.executescript(SCHEMA)
        for table, added in {
            "work_items": {
                "snapshot_json": "TEXT",
                "created_at": "TEXT",
                "accepted_at": "TEXT",
                "origin": "TEXT NOT NULL DEFAULT 'tracker'",
                "merge_commit_sha": "TEXT",
                "merged_at": "TEXT",
            },
            "jobs": {
                "plan_version": "INTEGER",
                "logical_id": "TEXT",
                "position": "INTEGER",
            },
            "attempts": {
                "inputs_json": "TEXT",
                "result_json": "TEXT",
                "heartbeat_at": "TEXT",
                "deadline": "TEXT",
                "pid": "INTEGER",
                "pid_identity": "TEXT",
                "cleanup_status": "TEXT",
                "credentials_scrubbed": "INTEGER NOT NULL DEFAULT 0",
                "release_id": "TEXT",
                "release_stage": "TEXT",
            },
            "workers": {
                "telemetry_json": "TEXT NOT NULL DEFAULT '{}'",
            },
        }.items():
            present = {
                row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")
            }
            for column, kind in added.items():
                if column not in present:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS proposals (
            root_id TEXT NOT NULL, version INTEGER NOT NULL, payload_json TEXT NOT NULL,
            approved_digest TEXT, actor TEXT, approved_at TEXT,
            PRIMARY KEY(root_id, version));
        CREATE TABLE IF NOT EXISTS manual_gates (
            root_id TEXT NOT NULL, candidate TEXT NOT NULL, name TEXT NOT NULL,
            actor TEXT NOT NULL, at TEXT NOT NULL, passed INTEGER NOT NULL,
            evidence TEXT NOT NULL, PRIMARY KEY(root_id, candidate, name));
        CREATE TABLE IF NOT EXISTS interruptions (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, job_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL UNIQUE, at TEXT NOT NULL, category TEXT NOT NULL,
            detail TEXT NOT NULL, outcome TEXT NOT NULL, verdict_json TEXT,
            actor TEXT, decided_at TEXT, resumed_by_attempt TEXT);
        CREATE INDEX IF NOT EXISTS interruptions_job ON interruptions(job_id, outcome);
        CREATE TABLE IF NOT EXISTS attempt_checkpoints (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, job_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL, sequence INTEGER NOT NULL, path TEXT NOT NULL,
            manifest_digest TEXT NOT NULL, workspace_digest TEXT NOT NULL,
            plan_digest TEXT NOT NULL, candidate_digest TEXT NOT NULL,
            detail_json TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(attempt_id, workspace_digest),
            FOREIGN KEY(root_id) REFERENCES work_items(id),
            FOREIGN KEY(job_id) REFERENCES jobs(id),
            FOREIGN KEY(attempt_id) REFERENCES attempts(id));
        CREATE TABLE IF NOT EXISTS completeness_assessments (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, candidate TEXT NOT NULL,
            evidence_digest TEXT NOT NULL, status TEXT NOT NULL,
            response_json TEXT, agent TEXT, model TEXT,
            reserved_cents INTEGER NOT NULL DEFAULT 0,
            cost_cents INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, settled_at TEXT,
            UNIQUE(root_id,candidate,evidence_digest),
            FOREIGN KEY(root_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS releases (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, kind TEXT NOT NULL,
            branch TEXT NOT NULL, commit_sha TEXT NOT NULL, status TEXT NOT NULL,
            pipeline_json TEXT NOT NULL, roots_json TEXT NOT NULL DEFAULT '[]',
            package_digest TEXT, rollback_of TEXT, reason TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL, created_at TEXT NOT NULL, closed_at TEXT,
            notes TEXT NOT NULL DEFAULT '', pruned INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS release_stages (
            release_id TEXT NOT NULL, stage TEXT NOT NULL, status TEXT NOT NULL,
            runner TEXT, started_at TEXT, ended_at TEXT, seconds REAL,
            evidence_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(release_id, stage));
        CREATE TABLE IF NOT EXISTS release_approvals (
            release_id TEXT NOT NULL, gate TEXT NOT NULL, actor TEXT NOT NULL,
            at TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(release_id, gate));
        CREATE TABLE IF NOT EXISTS release_confirmations (
            release_id TEXT NOT NULL, item TEXT NOT NULL, actor TEXT NOT NULL,
            at TEXT NOT NULL, evidence TEXT NOT NULL, package_digest TEXT,
            PRIMARY KEY(release_id, item));
        CREATE TABLE IF NOT EXISTS external_submissions (
            root_id TEXT NOT NULL, seq INTEGER NOT NULL, path TEXT NOT NULL,
            digest TEXT NOT NULL, plan_digest TEXT NOT NULL, base TEXT NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            PRIMARY KEY(root_id, seq));
        CREATE TABLE IF NOT EXISTS external_work (
            root_id TEXT PRIMARY KEY, actor TEXT NOT NULL, worktree TEXT,
            proposal_json TEXT, submitted INTEGER NOT NULL DEFAULT 0,
            consumed INTEGER NOT NULL DEFAULT 0,
            execution_mode TEXT NOT NULL DEFAULT 'external',
            requested_routes_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY(root_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS remediation_passes (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, pass_number INTEGER NOT NULL,
            candidate_sha TEXT NOT NULL, new_sha TEXT, attempt_id TEXT,
            status TEXT NOT NULL, findings_json TEXT NOT NULL DEFAULT '[]',
            dispositions_json TEXT NOT NULL DEFAULT '[]',
            prior_candidate_json TEXT NOT NULL DEFAULT '{}',
            prior_jobs_json TEXT NOT NULL DEFAULT '{}', failure TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL, completed_at TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS attempt_interventions (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, job_id TEXT NOT NULL,
            attempt_id TEXT, actor TEXT NOT NULL, message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL, delivered_at TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id),
            FOREIGN KEY(job_id) REFERENCES jobs(id));
        CREATE TABLE IF NOT EXISTS improvement_signals (
            signal TEXT NOT NULL, root_id TEXT NOT NULL, attempt_id TEXT,
            label TEXT NOT NULL, roles TEXT NOT NULL, detail TEXT NOT NULL,
            at TEXT NOT NULL, PRIMARY KEY(signal, root_id));
        CREATE TABLE IF NOT EXISTS external_reviews (
            root_id TEXT NOT NULL, candidate TEXT NOT NULL, pr_number INTEGER NOT NULL,
            url TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL,
            payload_json TEXT NOT NULL, PRIMARY KEY(root_id, candidate));
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, plan_version INTEGER NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            completion_condition TEXT NOT NULL DEFAULT '',
            owner_kind TEXT NOT NULL, owner_actor TEXT,
            required INTEGER NOT NULL DEFAULT 0, job_id TEXT, manual_gate TEXT,
            criterion_ids TEXT NOT NULL DEFAULT '[]', depends_on TEXT NOT NULL DEFAULT '[]',
            priority INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
            verification TEXT NOT NULL DEFAULT 'not_required',
            waiting_reason TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '',
            attempt_id TEXT, origin TEXT NOT NULL, created_by TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            completed_by TEXT, completed_at TEXT, evidence TEXT NOT NULL DEFAULT '',
            candidate TEXT, superseded_by TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id),
            FOREIGN KEY(job_id) REFERENCES jobs(id),
            FOREIGN KEY(attempt_id) REFERENCES attempts(id));
        CREATE TABLE IF NOT EXISTS task_events (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, task_id TEXT,
            attempt_id TEXT, source TEXT NOT NULL, actor TEXT NOT NULL,
            kind TEXT NOT NULL, payload_json TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            processed_at TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id),
            FOREIGN KEY(task_id) REFERENCES tasks(id));
        CREATE TABLE IF NOT EXISTS task_instructions (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, task_id TEXT NOT NULL,
            job_id TEXT, attempt_id TEXT, task_revision INTEGER NOT NULL,
            payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL,
            state TEXT NOT NULL, created_at TEXT NOT NULL, delivered_at TEXT,
            acknowledged_at TEXT, resolved_at TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id),
            FOREIGN KEY(task_id) REFERENCES tasks(id));
        CREATE TABLE IF NOT EXISTS task_documents (
            root_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
            generated_digest TEXT NOT NULL, imported_digest TEXT,
            generated_at TEXT NOT NULL, pending_path TEXT,
            FOREIGN KEY(root_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS supervisor_calls (
            id TEXT PRIMARY KEY, root_id TEXT NOT NULL, input_digest TEXT NOT NULL,
            request_json TEXT NOT NULL, response_json TEXT, status TEXT NOT NULL,
            cost_cents INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 1,
            reserved_cents INTEGER NOT NULL DEFAULT 0,
            UNIQUE(root_id,input_digest),
            FOREIGN KEY(root_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS release_items (
            release_id TEXT NOT NULL, work_item_id TEXT NOT NULL,
            commit_sha TEXT NOT NULL, included INTEGER NOT NULL DEFAULT 1,
            added_by TEXT NOT NULL, added_at TEXT NOT NULL,
            PRIMARY KEY(release_id,work_item_id),
            FOREIGN KEY(release_id) REFERENCES releases(id),
            FOREIGN KEY(work_item_id) REFERENCES work_items(id));
        CREATE TABLE IF NOT EXISTS commit_metrics (
            repo TEXT NOT NULL, commit_sha TEXT NOT NULL, stage TEXT NOT NULL,
            name TEXT NOT NULL, value REAL NOT NULL, attempt_id TEXT,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY(repo,commit_sha,stage,name));
        CREATE TABLE IF NOT EXISTS eval_runs (
            id TEXT PRIMARY KEY, suite TEXT NOT NULL, route_id TEXT,
            rubric_digest TEXT, baseline_id TEXT, status TEXT NOT NULL,
            started_at TEXT NOT NULL, ended_at TEXT, cost_cents INTEGER NOT NULL DEFAULT 0,
            report_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS eval_case_results (
            run_id TEXT NOT NULL, case_id TEXT NOT NULL, status TEXT NOT NULL,
            should_block INTEGER, blocked INTEGER, rules_json TEXT NOT NULL DEFAULT '[]',
            cost_cents INTEGER NOT NULL DEFAULT 0, latency_seconds REAL,
            detail_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(run_id,case_id),
            FOREIGN KEY(run_id) REFERENCES eval_runs(id));
        CREATE TABLE IF NOT EXISTS quality_observations (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, fingerprint TEXT NOT NULL,
            observed_at TEXT NOT NULL, title TEXT NOT NULL,
            evidence_json TEXT NOT NULL, root_ids_json TEXT NOT NULL DEFAULT '[]',
            what_happened TEXT NOT NULL, why_it_matters TEXT NOT NULL,
            category TEXT NOT NULL, similar_json TEXT NOT NULL DEFAULT '[]',
            confidence TEXT NOT NULL, created_at TEXT NOT NULL,
            UNIQUE(repo,fingerprint));
        CREATE TABLE IF NOT EXISTS quality_patterns (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, fingerprint TEXT NOT NULL,
            analyzed_at TEXT NOT NULL, name TEXT NOT NULL,
            supporting_json TEXT NOT NULL, root_cause TEXT NOT NULL,
            repetition_reason TEXT NOT NULL, prevention_layer TEXT NOT NULL,
            systemic_change TEXT NOT NULL, verification TEXT NOT NULL,
            confidence TEXT NOT NULL, uncertainty TEXT NOT NULL,
            approved_by TEXT, approved_at TEXT, improvement_root_id TEXT,
            UNIQUE(repo,fingerprint));
        CREATE TABLE IF NOT EXISTS quality_runs (
            id TEXT PRIMARY KEY, repo TEXT NOT NULL, kind TEXT NOT NULL,
            status TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
            evidence_count INTEGER NOT NULL DEFAULT 0,
            new_count INTEGER NOT NULL DEFAULT 0,
            duplicate_count INTEGER NOT NULL DEFAULT 0,
            inaccessible_json TEXT NOT NULL DEFAULT '[]',
            model TEXT, cost_cents INTEGER NOT NULL DEFAULT 0,
            error TEXT);
        CREATE TABLE IF NOT EXISTS quality_evidence_seen (
            repo TEXT NOT NULL, evidence_id TEXT NOT NULL, seen_at TEXT NOT NULL,
            run_id TEXT NOT NULL, PRIMARY KEY(repo,evidence_id));
        """)
        release_columns = {
            "version": "TEXT",
            "bundle_mode": "TEXT NOT NULL DEFAULT 'train'",
            "base_commit": "TEXT",
            "manifest_json": "TEXT NOT NULL DEFAULT '{}'",
            "unattributed_commits_json": "TEXT NOT NULL DEFAULT '[]'",
            "verify_next_poll_at": "TEXT",
            "verify_started_at": "TEXT",
        }
        present = {row[1] for row in self.conn.execute("PRAGMA table_info(releases)")}
        for column, kind in release_columns.items():
            if column not in present:
                self.conn.execute(f"ALTER TABLE releases ADD COLUMN {column} {kind}")
        confirmation_columns = {
            row[1]
            for row in self.conn.execute("PRAGMA table_info(release_confirmations)")
        }
        if "package_digest" not in confirmation_columns:
            self.conn.execute(
                "ALTER TABLE release_confirmations ADD COLUMN package_digest TEXT"
            )
        present = {
            row[1] for row in self.conn.execute("PRAGMA table_info(supervisor_calls)")
        }
        for column in (
            "requests INTEGER NOT NULL DEFAULT 1",
            "reserved_cents INTEGER NOT NULL DEFAULT 0",
        ):
            if column.split()[0] not in present:
                self.conn.execute(f"ALTER TABLE supervisor_calls ADD COLUMN {column}")
        pattern_columns = {
            row[1] for row in self.conn.execute("PRAGMA table_info(quality_patterns)")
        }
        if "improvement_root_id" not in pattern_columns:
            self.conn.execute(
                "ALTER TABLE quality_patterns ADD COLUMN improvement_root_id TEXT"
            )
        ext_columns = {
            row[1] for row in self.conn.execute("PRAGMA table_info(external_work)")
        }
        for column, kind in (
            ("execution_mode", "TEXT NOT NULL DEFAULT 'external'"),
            ("requested_routes_json", "TEXT NOT NULL DEFAULT '{}'"),
        ):
            if column not in ext_columns:
                self.conn.execute(
                    f"ALTER TABLE external_work ADD COLUMN {column} {kind}"
                )
        remediation_columns = {
            row[1] for row in self.conn.execute("PRAGMA table_info(remediation_passes)")
        }
        for column, kind in (
            ("prior_candidate_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("prior_jobs_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("failure", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in remediation_columns:
                self.conn.execute(
                    f"ALTER TABLE remediation_passes ADD COLUMN {column} {kind}"
                )
        # Jobs created before these columns existed carry the same facts in spec_json
        # and a numeric position prefix in their identifier.
        self.conn.execute(
            """UPDATE jobs SET
            plan_version=COALESCE(json_extract(spec_json,'$.version'),1),
            logical_id=json_extract(spec_json,'$.logical_id'),
            position=CAST(substr(id,1,instr(id,'_')-1) AS INTEGER)
            WHERE plan_version IS NULL"""
        )
        self.conn.executescript("""
        CREATE INDEX IF NOT EXISTS jobs_root ON jobs(work_item_id, plan_version, position);
        CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status);
        CREATE INDEX IF NOT EXISTS attempts_job ON attempts(job_id);
        CREATE INDEX IF NOT EXISTS attempts_status ON attempts(status);
        CREATE INDEX IF NOT EXISTS attempts_release ON attempts(release_id, release_stage);
        CREATE INDEX IF NOT EXISTS evidence_attempt ON evidence(attempt_id);
        CREATE INDEX IF NOT EXISTS audit_action ON audit(action, at);
        CREATE INDEX IF NOT EXISTS costs_root ON costs(root_id);
        CREATE INDEX IF NOT EXISTS tasks_root ON tasks(root_id, plan_version, priority, created_at);
        CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
        CREATE INDEX IF NOT EXISTS task_events_root ON task_events(root_id, created_at);
        CREATE INDEX IF NOT EXISTS task_instructions_attempt ON task_instructions(attempt_id, state);
        CREATE INDEX IF NOT EXISTS attempt_checkpoints_job
            ON attempt_checkpoints(job_id, sequence, created_at);
        CREATE INDEX IF NOT EXISTS release_items_work ON release_items(work_item_id);
        CREATE INDEX IF NOT EXISTS commit_metrics_commit ON commit_metrics(repo,commit_sha);
        CREATE INDEX IF NOT EXISTS quality_observations_repo
            ON quality_observations(repo,created_at);
        CREATE INDEX IF NOT EXISTS quality_patterns_repo
            ON quality_patterns(repo,analyzed_at);
        CREATE UNIQUE INDEX IF NOT EXISTS quality_one_running_kind
            ON quality_runs(repo,kind) WHERE status='running';
        """)
        recorded = self.conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        current = int(recorded[0]) if recorded else MIN_SCHEMA_VERSION
        for step in range(current + 1, SCHEMA_VERSION + 1):
            with self.conn:
                MIGRATIONS[step](self.conn)
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) VALUES ('schema_version',?)",
                    (str(step),),
                )
        if not recorded:
            with self.conn:
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key,value) VALUES ('schema_version',?)",
                    (str(SCHEMA_VERSION),),
                )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()
        with _OWNER_LOCK:
            owner = _OWNERS.get(self._owner_key)
            if owner and owner[2] == 1:
                owner[1].close()
                del _OWNERS[self._owner_key]
            elif owner:
                _OWNERS[self._owner_key] = (owner[0], owner[1], owner[2] - 1)

    @contextmanager
    def transaction(self):
        """Serialize a complete policy decision, including across SQLite connections."""
        with self._lock:
            outer = self._transaction_depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._transaction_depth += 1
            try:
                yield
                if outer:
                    self.conn.commit()
            except BaseException:
                if outer:
                    self.conn.rollback()
                raise
            finally:
                self._transaction_depth -= 1

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            if not self._transaction_depth:
                self.conn.commit()
            return cur

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.conn.execute(sql, params))

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        references = self.one("SELECT value FROM meta WHERE key='execution_references'")
        if references:
            mapping = json.loads(references["value"])
            if str(value) in mapping:
                return self.state_dir.resolve() / mapping[str(value)]
        row = self.one("SELECT value FROM meta WHERE key='restore_origins'")
        if row and path.is_absolute():
            for original_value in json.loads(row["value"]):
                original = Path(original_value)
                if path.is_relative_to(original):
                    return self.state_dir.resolve() / path.relative_to(original)
        return path

    def audit(self, actor: str, action: str, payload: dict[str, Any]) -> None:
        self.execute(
            "INSERT INTO audit(id, at, actor, action, payload_json) VALUES (?,?,?,?,?)",
            (new_id("aud"), now_iso(), actor, action, json.dumps(payload)),
        )
        from dark_factory import log

        log.event(action, actor, payload)

    def set_op(self, key: str, value: str, actor: str) -> None:
        self.execute(
            "INSERT INTO ops(key, value, actor, at) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, actor=excluded.actor, at=excluded.at",
            (key, value, actor, now_iso()),
        )
        self.audit(actor, f"ops.{key}", {"value": value})

    def get_op(self, key: str, default: str = "off") -> str:
        row = self.one("SELECT value FROM ops WHERE key=?", (key,))
        return row["value"] if row else default

    def save_config_revision(self, digest: str, body: str, valid: bool) -> None:
        self.execute(
            "INSERT OR REPLACE INTO config_revisions(digest, body, valid, loaded_at) VALUES (?,?,?,?)",
            (digest, body, 1 if valid else 0, now_iso()),
        )

    def last_valid_config(self) -> str | None:
        row = self.one(
            "SELECT body FROM config_revisions WHERE valid=1 ORDER BY loaded_at DESC LIMIT 1"
        )
        return row["body"] if row else None
