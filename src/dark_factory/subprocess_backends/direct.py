"""Direct OS subprocess backend using isolated process groups."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import tempfile
import time
from typing import Any

from dark_factory.runner import (
    OutputLimitExceeded,
    RunnerCancelled,
    RunnerError,
    RunnerTimeout,
)
from dark_factory.subprocess_backends.base import AgentStatus, BackendHandle


class DirectBackend:
    """Run commands directly as a child process group with strict teardown."""

    name = "direct"

    def check_health(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "available": True,
            "server_reachable": True,
            "detail": "native direct process-group supervision",
        }

    def get_status(self, target_id: str) -> AgentStatus:
        return AgentStatus(state="unknown", source=self.name)

    def capture_output(self, target_id: str, max_chars: int = 2000) -> str:
        return ""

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
        if not argv or not all(isinstance(x, str) for x in argv):
            raise RunnerError("argv must be a non-empty list of strings")
        if timeout_seconds <= 0 or max_output_bytes <= 0:
            raise RunnerError("time and output limits must be positive")
        with (
            tempfile.TemporaryFile() as request,
            selectors.DefaultSelector() as selector,
        ):
            request.write(stdin)
            request.seek(0)
            proc = subprocess.Popen(
                argv,
                stdin=request,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
            chunks = {"stdout": bytearray(), "stderr": bytearray()}
            deadline = time.monotonic() + timeout_seconds
            total = 0
            try:
                if on_handle:
                    on_handle(BackendHandle(backend=self.name, target_id=str(proc.pid)))
                if on_start:
                    on_start(proc.pid)
                assert proc.stdout is not None and proc.stderr is not None
                for name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ, name)
                while selector.get_map() or proc.poll() is None:
                    if should_stop and should_stop():
                        raise RunnerCancelled("command cancelled")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RunnerTimeout(
                            f"command timed out after {timeout_seconds}s"
                        )
                    for key, _ in selector.select(min(remaining, 0.1)):
                        data = os.read(key.fileobj.fileno(), 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(data)
                        if total > max_output_bytes:
                            raise OutputLimitExceeded(
                                "stdout/stderr exceeded output limit"
                            )
                        chunks[key.data].extend(data)
                        if on_output:
                            on_output(key.data, data)
                return proc.wait(), bytes(chunks["stdout"]), bytes(chunks["stderr"])
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    if proc.poll() is None:
                        raise
                proc.wait()
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
