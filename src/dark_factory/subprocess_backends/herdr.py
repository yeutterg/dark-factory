"""Herdr terminal workspace manager backend for observable agent/check subprocesses."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from dark_factory.runner import RunnerError
from dark_factory.subprocess_backends.base import (
    AGENT_STATUS_STATES,
    AgentStatus,
    BackendHandle,
)
from dark_factory.subprocess_backends.shim import supervise_via_multiplexer


def _parse_herdr_status(output: str) -> AgentStatus:
    text = (output or "").strip()
    if not text:
        return AgentStatus(state="unknown", source="herdr")
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        nested = data.get("agent")
        container: dict[str, Any] = nested if isinstance(nested, dict) else data
        raw_state = (
            str(container.get("state") or container.get("status") or "").strip().lower()
        )
        state = raw_state if raw_state in AGENT_STATUS_STATES else "unknown"
        kind = str(container.get("kind") or "").strip().lower()
        message = str(
            container.get("message") or container.get("detail") or ""
        ).strip()[:300]
        return AgentStatus(state=state, kind=kind, message=message, source="herdr")
    for line in text.splitlines():
        lower = line.strip().lower()
        for prefix in ("state:", "status:", "agent_state:"):
            if lower.startswith(prefix):
                val = lower.split(":", 1)[1].strip().split()[0]
                if val in AGENT_STATUS_STATES:
                    return AgentStatus(state=val, source="herdr")
    return AgentStatus(state="unknown", source="herdr")


_ID_RE = re.compile(
    r"\b(?:pane[_-][A-Za-z0-9_-]+|[0-9a-f]{8,36}|[A-Za-z0-9_-]{4,64})\b"
)


def _extract_id(output: str, keys: tuple[str, ...]) -> str:
    text = output.strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in keys:
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for nested_key in ("pane", "workspace", "result", "data"):
            nested = data.get(nested_key)
            if isinstance(nested, dict):
                for key in keys:
                    val = nested.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    for line in text.splitlines():
        for prefix in ("pane_id:", "pane:", "id:"):
            if line.lower().startswith(prefix):
                candidate = line.split(":", 1)[1].strip()
                if candidate:
                    return candidate.split()[0]
    match = _ID_RE.search(text)
    return match.group(0) if match else ""


class HerdrBackend:
    """Run supervised subprocesses inside Herdr panes via the isolated runner shim."""

    name = "herdr"

    def __init__(
        self,
        *,
        binary: str = "herdr",
        session: str = "dark-factory",
        workspace: str = "dark-factory",
        machine: str = "",
        keep_open: bool = False,
    ) -> None:
        self.binary = binary
        self.session = session
        self.workspace = workspace
        self.machine = machine
        self.keep_open = keep_open

    def _base_argv(self) -> list[str]:
        exe = shutil.which(self.binary) or self.binary
        argv = [exe]
        if self.session:
            argv += ["--session", self.session]
        if self.machine:
            argv += ["--machine", self.machine]
        return argv

    def _run(
        self, args: list[str], timeout: float = 10.0
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self._base_argv(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def check_health(self) -> dict[str, Any]:
        exe = shutil.which(self.binary)
        if not exe:
            return {
                "backend": self.name,
                "available": False,
                "server_reachable": False,
                "detail": f"binary {self.binary!r} not found on PATH",
            }
        try:
            proc = self._run(["status", "--json", "server"], timeout=5.0)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "backend": self.name,
                "available": True,
                "server_reachable": False,
                "detail": str(exc),
            }
        reachable = proc.returncode == 0
        detail = (proc.stdout or proc.stderr or "").strip()[:300]
        return {
            "backend": self.name,
            "available": True,
            "server_reachable": reachable,
            "session": self.session,
            "machine": self.machine,
            "detail": detail
            or ("herdr server reachable" if reachable else "herdr server unavailable"),
        }

    def _launch(self, shim_argv: list[str], cwd: Path, label: str) -> BackendHandle:
        # Try splitting a pane cleanly without stealing focus; fall back to creating a workspace.
        pane_id = ""
        split = self._run(["pane", "split", "--no-focus", "--cwd", str(cwd)])
        if split.returncode == 0:
            pane_id = _extract_id(split.stdout, ("pane_id", "id"))
        if not pane_id:
            ws = self._run(
                [
                    "workspace",
                    "create",
                    "--no-focus",
                    "--label",
                    self.workspace or "dark-factory",
                    "--cwd",
                    str(cwd),
                ]
            )
            if ws.returncode != 0:
                raise RunnerError(
                    f"herdr failed to create pane/workspace: {(ws.stderr or split.stderr).strip()[:500]}"
                )
            pane_id = _extract_id(ws.stdout, ("pane_id", "active_pane_id", "id"))
            if not pane_id:
                ws_id = _extract_id(ws.stdout, ("workspace_id", "id"))
                listed = self._run(
                    ["pane", "list", *(["--workspace", ws_id] if ws_id else [])]
                )
                pane_id = _extract_id(listed.stdout, ("pane_id", "id"))
        if not pane_id:
            raise RunnerError("herdr did not return a pane identifier")

        run_proc = self._run(["pane", "run", pane_id, *shim_argv])
        if run_proc.returncode != 0:
            try:
                self._run(["pane", "close", pane_id], timeout=5.0)
            except Exception:
                pass
            raise RunnerError(
                f"herdr pane run failed: {(run_proc.stderr or run_proc.stdout).strip()[:500]}"
            )
        if label:
            try:
                self._run(["pane", "rename", pane_id, label[:80]], timeout=3.0)
            except Exception:
                pass
        self.report_agent_state(pane_id, "working", label or "dark-factory")
        return BackendHandle(
            backend=self.name,
            target_id=pane_id,
            session=self.session,
            attach_command=[*self._base_argv(), "pane", "focus", pane_id],
        )

    def _is_alive(self, handle: BackendHandle) -> bool:
        try:
            proc = self._run(["pane", "get", handle.target_id], timeout=5.0)
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _close(self, handle: BackendHandle) -> None:
        self._run(["pane", "close", handle.target_id], timeout=5.0)

    def send_input(self, target_id: str, text: str) -> bool:
        """Send live terminal text to a running Herdr pane."""
        proc = self._run(["pane", "send-text", target_id, text], timeout=5.0)
        return proc.returncode == 0

    def get_status(self, target_id: str) -> AgentStatus:
        """Read native agent lifecycle status for a Herdr pane."""
        if not target_id:
            return AgentStatus(state="unknown", source=self.name)
        try:
            proc = self._run(["agent", "get", target_id], timeout=5.0)
        except (OSError, subprocess.TimeoutExpired):
            return AgentStatus(state="unknown", source=self.name)
        if proc.returncode != 0:
            return AgentStatus(state="unknown", source=self.name)
        return _parse_herdr_status(proc.stdout)

    def capture_output(self, target_id: str, max_chars: int = 2000) -> str:
        """Read a bounded tail of terminal output from a Herdr pane."""
        if not target_id or max_chars <= 0:
            return ""
        try:
            proc = self._run(["pane", "read", target_id], timeout=5.0)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "")[-max_chars:]

    def report_agent_state(
        self, target_id: str, state: str, label: str = "dark-factory", message: str = ""
    ) -> bool:
        """Best-effort publish of lifecycle state for sandboxed agents in Herdr."""
        if not target_id or state not in {"idle", "working", "blocked", "unknown"}:
            return False
        args = [
            "pane",
            "report-agent",
            "--source",
            "dark-factory",
            "--agent",
            (label or "dark-factory")[:64],
            "--state",
            state,
        ]
        if message:
            args += ["--message", message[:200]]
        args.append(target_id)
        try:
            proc = self._run(args, timeout=3.0)
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def supervise(
        self,
        argv,
        stdin,
        timeout_seconds,
        cwd,
        env,
        *,
        max_output_bytes,
        should_stop=None,
        on_output=None,
        on_start=None,
        on_handle=None,
        runtime_dir=None,
        label=None,
        redactions=None,
    ):
        return supervise_via_multiplexer(
            backend_name=self.name,
            launch=self._launch,
            close=self._close,
            is_alive=self._is_alive,
            keep_open=self.keep_open,
            argv=argv,
            stdin=stdin,
            timeout_seconds=timeout_seconds,
            cwd=Path(cwd),
            env=env,
            max_output_bytes=max_output_bytes,
            should_stop=should_stop,
            on_output=on_output,
            on_start=on_start,
            on_handle=on_handle,
            runtime_dir=runtime_dir,
            label=label,
            redactions=redactions,
        )
