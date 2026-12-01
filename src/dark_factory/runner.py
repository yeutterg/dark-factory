"""Run named commands with argument arrays, limits, and JSON contracts."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from dark_factory.contracts import ContractError, make_request, validate_result


class RunnerError(RuntimeError):
    pass


class RunnerTimeout(RunnerError):
    pass


class RunnerCancelled(RunnerError):
    pass


class OutputLimitExceeded(RunnerError):
    pass


class CommandRunner:
    def __init__(
        self,
        workdir: Path,
        max_output_bytes: int = 2_000_000,
        backend: Any | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.max_output_bytes = max_output_bytes
        self._backend = backend

    def _get_backend(self) -> Any:
        if self._backend is not None:
            return self._backend
        from dark_factory.subprocess_backends.direct import DirectBackend

        return DirectBackend()

    def run_json(
        self,
        argv: list[str],
        operation: str,
        payload: dict[str, Any],
        request_id: str,
        timeout_seconds: int,
        env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not argv or not all(isinstance(x, str) for x in argv):
            raise RunnerError("argv must be a non-empty list of strings")
        request = make_request(operation, payload, request_id)
        stdin = json.dumps(request).encode("utf-8")
        merged = os.environ.copy()
        if env:
            merged.update(env)
        # Controller JSON adapters always execute directly, never inside a user multiplexer.
        from dark_factory.subprocess_backends.direct import DirectBackend

        code, stdout, stderr = DirectBackend().supervise(
            argv,
            stdin,
            timeout_seconds,
            self.workdir,
            merged,
            max_output_bytes=self.max_output_bytes,
        )
        if code != 0:
            err = stderr.decode("utf-8", errors="replace")[-2000:]
            raise RunnerError(f"command exited {code}: {err}")
        text = stdout.decode("utf-8")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ContractError("invalid JSON on stdout") from exc
        return validate_result(data, operation, request_id)

    def supervise(
        self,
        argv,
        stdin,
        timeout_seconds,
        cwd,
        env,
        *,
        should_stop=None,
        on_output=None,
        on_start=None,
        on_handle=None,
        runtime_dir=None,
        label=None,
        redactions=None,
    ):
        """Run argv with bounded time, output, and guaranteed descendant teardown."""
        return self._get_backend().supervise(
            argv,
            stdin,
            timeout_seconds,
            cwd,
            env,
            max_output_bytes=self.max_output_bytes,
            should_stop=should_stop,
            on_output=on_output,
            on_start=on_start,
            on_handle=on_handle,
            runtime_dir=runtime_dir,
            label=label,
            redactions=redactions,
        )


def process_identity(pid) -> str:
    """Start time of a process, used to tell a recorded PID from a reused one."""
    if type(pid) is not int or pid < 1:
        return ""
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C"},
    )
    return result.stdout.strip() if result.returncode == 0 else ""
