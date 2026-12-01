"""Shared types and protocol for switchable subprocess execution backends."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

BACKEND_NAMES = frozenset({"direct", "herdr", "rex"})
SCOPE_NAMES = frozenset({"harnesses", "attempts"})
AGENT_STATUS_STATES = frozenset(
    {"working", "idle", "blocked", "done", "error", "unknown"}
)


@dataclass(frozen=True)
class AgentStatus:
    """Normalized agent lifecycle status reported by a subprocess backend."""

    state: str = "unknown"
    kind: str = ""  # "", "permission", "question", "auth"
    message: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "kind": self.kind,
            "message": self.message,
            "source": self.source,
        }


DEFAULT_SUBPROCESS_CONFIG: dict[str, Any] = {
    "backend": "direct",
    "scope": "attempts",
    "keep_open": False,
    "herdr": {
        "binary": "herdr",
        "session": "dark-factory",
        "workspace": "dark-factory",
        "machine": "",
    },
    "rex": {
        "binary": "rex",
        "session": "dark-factory",
        "server": "",
        "window": "",
        "autostart": False,
    },
}


@dataclass(frozen=True)
class BackendHandle:
    """Operator-visible identity of a live subprocess in a multiplexer backend."""

    backend: str
    target_id: str = ""
    session: str = ""
    attach_command: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "target_id": self.target_id,
            "session": self.session,
            "attach_command": list(self.attach_command),
        }


class SubprocessBackend(Protocol):
    name: str

    def check_health(self) -> dict[str, Any]:
        """Read-only check for binary availability and server reachability."""
        ...

    def supervise(
        self,
        argv: list[str],
        stdin: bytes,
        timeout_seconds: float,
        cwd: Path,
        env: dict[str, str],
        *,
        max_output_bytes: int,
        should_stop: Callable[[], bool] | None = None,
        on_output: Callable[[str, bytes], None] | None = None,
        on_start: Callable[[int], None] | None = None,
        on_handle: Callable[[BackendHandle], None] | None = None,
        runtime_dir: Path | None = None,
        label: str | None = None,
        redactions: list[str] | None = None,
    ) -> tuple[int, bytes, bytes]:
        """Execute ``argv`` with bounded time, output, and guaranteed teardown."""
        ...
