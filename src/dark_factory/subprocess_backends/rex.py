"""Rex server multiplexer backend for observable local/remote agent subprocesses."""

from __future__ import annotations

import json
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

_REX_STATE_PRIORITY = {
    "blocked": 5,
    "error": 4,
    "working": 3,
    "done": 2,
    "idle": 1,
    "unknown": 0,
}


def _parse_rex_program_status(output: str) -> AgentStatus:
    text = (output or "").strip()
    if not text:
        return AgentStatus(state="unknown", source="rex")
    try:
        data = json.loads(text)
    except ValueError:
        return AgentStatus(state="unknown", source="rex")
    if not isinstance(data, dict):
        return AgentStatus(state="unknown", source="rex")
    records = data.get("records")
    if not isinstance(records, list) or not records:
        return AgentStatus(state="unknown", source="rex")
    best = AgentStatus(state="unknown", source="rex")
    best_rank = -1
    for rec in records:
        if not isinstance(rec, dict):
            continue
        raw_state = str(rec.get("state") or "idle").strip().lower()
        state = raw_state if raw_state in AGENT_STATUS_STATES else "idle"
        rank = _REX_STATE_PRIORITY.get(state, 0)
        if rank >= best_rank:
            best_rank = rank
            kind = str(rec.get("kind") or "").strip().lower()
            if kind not in {"permission", "question", "auth"}:
                kind = ""
            message = str(rec.get("msg") or rec.get("title") or "").strip()[:300]
            best = AgentStatus(state=state, kind=kind, message=message, source="rex")
    return best


def _extract_block_id_from_obj(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("block_id", "id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    block_ids = data.get("block_ids")
    if isinstance(block_ids, list):
        for item in block_ids:
            if isinstance(item, str) and item.strip():
                return item.strip()
    block = data.get("block")
    if isinstance(block, dict):
        for key in ("id", "block_id"):
            val = block.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def _extract_block_id(output: str) -> str:
    text = output.strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if parsed is not None:
        found = _extract_block_id_from_obj(parsed)
        if found:
            return found
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        found = _extract_block_id_from_obj(data)
        if found:
            return found
    return ""


class RexBackend:
    """Run supervised subprocesses in Rex server blocks via the isolated shim."""

    name = "rex"

    def __init__(
        self,
        *,
        binary: str = "rex",
        session: str = "dark-factory",
        server: str = "",
        window: str = "",
        autostart: bool = False,
        keep_open: bool = False,
    ) -> None:
        self.binary = binary
        self.session = session
        self.server = server
        self.window = window
        self.autostart = autostart
        self.keep_open = keep_open

    def _base_argv(self, *, force_no_autostart: bool = False) -> list[str]:
        exe = shutil.which(self.binary) or self.binary
        argv = [exe]
        if self.server:
            argv += ["-S", self.server]
        auto = False if force_no_autostart else self.autostart
        argv.append(f"--autostart={'true' if auto else 'false'}")
        return argv

    def _run(
        self,
        args: list[str],
        *,
        timeout: float = 10.0,
        force_no_autostart: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self._base_argv(force_no_autostart=force_no_autostart), *args],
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
            proc = self._run(
                ["server", "status", "--json"],
                timeout=5.0,
                force_no_autostart=True,
            )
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
            "server": self.server or "local",
            "session": self.session,
            "detail": detail
            or ("rex server reachable" if reachable else "rex server unavailable"),
        }

    def _ensure_session(self) -> str:
        """Reuse an existing Rex session matching label/id, creating one only if absent."""
        if not self.session:
            return ""
        try:
            listed = self._run(["session", "ls", "--json"], timeout=5.0)
            if listed.returncode == 0 and listed.stdout.strip():
                data = json.loads(listed.stdout)
                sessions = data.get("sessions") if isinstance(data, dict) else None
                if isinstance(sessions, list):
                    for item in sessions:
                        if not isinstance(item, dict):
                            continue
                        sid = str(
                            item.get("session_id") or item.get("id") or ""
                        ).strip()
                        lbl = str(item.get("label") or "").strip()
                        if self.session in {sid, lbl}:
                            return sid or self.session
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
        created = self._run(["session", "new", self.session, "--json"], timeout=5.0)
        if created.returncode == 0 and created.stdout.strip():
            try:
                cdata = json.loads(created.stdout)
                if isinstance(cdata, dict):
                    sid = str(cdata.get("session_id") or cdata.get("id") or "").strip()
                    if sid:
                        return sid
            except ValueError:
                pass
        return self.session

    def _launch(self, shim_argv: list[str], cwd: Path, label: str) -> BackendHandle:
        target_session = self._ensure_session()
        args = [
            "run",
            "--shell=none",
            "--focus=false",
            "--json",
            "-c",
            str(cwd),
            "--label",
            (label or "dark-factory")[:80],
        ]
        if target_session:
            args += ["-s", target_session]
        if self.window:
            args += ["-w", self.window]
        if self.keep_open:
            args.append("--keep-open")
        args += ["--", *shim_argv]
        proc = self._run(args, timeout=10.0)
        if proc.returncode != 0:
            raise RunnerError(
                f"rex run failed: {(proc.stderr or proc.stdout).strip()[:500]}"
            )
        block_id = _extract_block_id(proc.stdout)
        if not block_id:
            raise RunnerError("rex run did not return a block identifier")
        attach = [shutil.which(self.binary) or self.binary]
        if self.server:
            attach += ["-S", self.server]
        attach += ["focus", block_id]
        return BackendHandle(
            backend=self.name,
            target_id=block_id,
            session=self.session,
            attach_command=attach,
        )

    def _is_alive(self, handle: BackendHandle) -> bool:
        try:
            proc = self._run(
                ["block", "inspect", handle.target_id, "--json"],
                timeout=5.0,
                force_no_autostart=True,
            )
            return proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _close(self, handle: BackendHandle) -> None:
        self._run(
            ["block", "close", handle.target_id],
            timeout=5.0,
            force_no_autostart=True,
        )

    def send_input(self, target_id: str, text: str) -> bool:
        """Send live terminal text to a running Rex block."""
        proc = self._run(
            ["block", "send", target_id, text],
            timeout=5.0,
            force_no_autostart=True,
        )
        return proc.returncode == 0

    def get_status(self, target_id: str) -> AgentStatus:
        """Read OSC 7501 program_status records from a Rex terminal block."""
        if not target_id:
            return AgentStatus(state="unknown", source=self.name)
        try:
            proc = self._run(
                ["block", "call", "program_status", "-b", target_id],
                timeout=5.0,
                force_no_autostart=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return AgentStatus(state="unknown", source=self.name)
        if proc.returncode != 0:
            return AgentStatus(state="unknown", source=self.name)
        return _parse_rex_program_status(proc.stdout)

    def capture_output(self, target_id: str, max_chars: int = 2000) -> str:
        """Read a bounded tail of terminal output from a Rex block."""
        if not target_id or max_chars <= 0:
            return ""
        try:
            proc = self._run(
                ["block", "capture", "-b", target_id, "--trim"],
                timeout=5.0,
                force_no_autostart=True,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if proc.returncode != 0:
            return ""
        return (proc.stdout or "")[-max_chars:]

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
