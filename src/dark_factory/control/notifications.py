"""Best-effort, deduplicated notifications for human gates and terminal states."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from dark_factory.control.base import ControllerCore
from dark_factory.store import now_iso

HUMAN_CHANGE = {"awaiting_approval", "awaiting_review", "interrupted"}
HUMAN_RELEASE = {
    "awaiting_package_approval",
    "verifying",
    "awaiting_promotion_approval",
}


class NotificationMixin(ControllerCore):
    """Emit state changes without giving the adapter any controller authority."""

    @staticmethod
    def _notification_digest(payload: dict) -> str:
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def _notification_candidates(self) -> list[dict]:
        base = self.cfg.notifications["web_base_url"] + "/operator/dashboard"
        found = []
        for row in self.store.query(
            "SELECT * FROM work_items ORDER BY created_at,rowid"
        ):
            if (
                row["status"] == "awaiting_review"
                and row["snapshot_json"]
                and self._external(row["id"], row).get("review_phase") == "pending"
            ):
                continue
            event = (
                "needs_human"
                if row["status"] in HUMAN_CHANGE
                else "failed"
                if row["status"] == "failed"
                else None
            )
            if event:
                found.append(
                    {
                        "event": event,
                        "repo": row["repo"],
                        "entity_kind": "change",
                        "entity_id": row["id"],
                        "title": row["title"],
                        "stage": row["status"],
                        "reason": "",
                        "deep_link": base
                        + "?"
                        + urlencode({"work_item_id": row["id"]}),
                    }
                )
        for row in self.store.query(
            "SELECT id,repo,kind,version,status,reason FROM releases ORDER BY created_at,rowid"
        ):
            event = (
                "needs_human"
                if row["status"] in HUMAN_RELEASE
                else "failed"
                if row["status"] == "failed"
                else "released"
                if row["status"] == "released"
                else None
            )
            if event:
                title = f"{row['repo']} {row['kind']}"
                if row["version"]:
                    title += f" {row['version']}"
                found.append(
                    {
                        "event": event,
                        "repo": row["repo"],
                        "entity_kind": "release",
                        "entity_id": row["id"],
                        "title": title,
                        "stage": row["status"],
                        "reason": row["reason"] or "",
                        "deep_link": base + "?" + urlencode({"release_id": row["id"]}),
                    }
                )
        return found

    def notification_tick(self) -> int:
        """Send each exact state once; adapter failures remain retryable."""
        if not self.cfg.notifications["enabled"]:
            return 0
        command = self.cfg.commands["notify"]
        sent = 0
        for payload in self._notification_candidates():
            digest = self._notification_digest(payload)
            key = (
                "notify:"
                + payload["entity_kind"]
                + ":"
                + payload["entity_id"]
                + ":"
                + payload["event"]
                + ":"
                + digest
            )
            request_id = "notify_" + digest[:24]
            with self.store.transaction():
                existing = self.store.one(
                    "SELECT value,at FROM ops WHERE key=?", (key,)
                )
                if existing and existing["value"] == "delivered":
                    continue
                if existing and datetime.fromisoformat(existing["at"]) > datetime.now(
                    UTC
                ) - timedelta(seconds=max(60, command.timeout_seconds * 2)):
                    continue
                self.store.execute(
                    """INSERT INTO ops(key,value,actor,at) VALUES (?,?,'notification',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                    actor=excluded.actor,at=excluded.at""",
                    (key, "pending", now_iso()),
                )
            try:
                result = self.runner.run_json(
                    command.command,
                    "notify",
                    payload,
                    request_id,
                    command.timeout_seconds,
                )
            except Exception as exc:
                self.store.execute(
                    """UPDATE ops SET value='ambiguous',at=?
                    WHERE key=? AND value='pending'""",
                    (now_iso(), key),
                )
                self.store.audit(
                    "controller",
                    "notification.error",
                    {
                        "entity": payload["entity_id"],
                        "event": payload["event"],
                        "error": str(exc)[:500],
                    },
                )
                continue
            if result["ok"] is False:
                self.store.execute(
                    "DELETE FROM ops WHERE key=? AND value='pending'", (key,)
                )
                self.store.audit(
                    "controller",
                    "notification.rejected",
                    {
                        "entity": payload["entity_id"],
                        "event": payload["event"],
                        "error": result.get("error")
                        or "notify adapter rejected event",
                    },
                )
                continue
            self.store.execute(
                "UPDATE ops SET value='delivered',at=? WHERE key=? AND value='pending'",
                (now_iso(), key),
            )
            self.store.audit(
                "controller",
                "notification.sent",
                {"entity": payload["entity_id"], "event": payload["event"]},
            )
            sent += 1
        return sent
