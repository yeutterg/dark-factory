"""Isolated runner shim and multiplexer supervision harness.

Multiplexers (Herdr, Rex) run commands in PTYs. This shim preserves exact raw
stdout/stderr streams, bounded output limits, secret redaction, and PGID
teardown while mirroring redacted output to the PTY for live observation.
"""

from __future__ import annotations

import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from dark_factory.redaction import redact
from dark_factory.runner import (
    OutputLimitExceeded,
    RunnerCancelled,
    RunnerError,
    RunnerTimeout,
)
from dark_factory.subprocess_backends.base import BackendHandle


def _emit_osc_7501(state: str, title: str = "", msg: str = "") -> None:
    """Emit a lightweight OSC 7501 program_status sequence for Rex blocks."""
    clean_title = (title or "dark-factory").replace(";", " ").replace("\x07", "")[:64]
    parts = [f"state={state}", "app=dark-factory", f"title={clean_title}"]
    if msg:
        clean_msg = msg.replace(";", " ").replace("\x07", "").replace("\n", " ")[:120]
        parts.append(f"msg={clean_msg}")
    try:
        sys.stdout.write(f"\x1b]7501;{';'.join(parts)}\x07")
        sys.stdout.flush()
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def _kill_pgid(pid: int | None) -> None:
    if not pid or pid < 1:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_wrapped(spec_path: Path) -> int:
    """Execute one supervised command from a mode-0600 spec file inside a PTY."""
    try:
        raw = spec_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        sys.stderr.write(
            f"[dark-factory] attempt spec {spec_path.name} already consumed or cleaned up; exiting.\n"
        )
        sys.stderr.flush()
        return 0
    # Remove the spec file immediately so environment secrets do not linger on disk.
    try:
        spec_path.unlink()
    except OSError:
        pass
    spec = json.loads(raw)
    argv: list[str] = spec["argv"]
    cwd = Path(spec["cwd"])
    env: dict[str, str] = spec["env"]
    stdin_path = Path(spec["stdin_path"])
    stdout_path = Path(spec["stdout_path"])
    stderr_path = Path(spec["stderr_path"])
    pid_path = Path(spec["pid_path"])
    exit_path = Path(spec["exit_path"])
    cancel_path = Path(spec["cancel_path"])
    timeout_seconds = float(spec["timeout_seconds"])
    max_output_bytes = int(spec["max_output_bytes"])
    redactions: list[str] = spec.get("redactions") or []
    label = str(spec.get("label") or "")
    backend_name = str(spec.get("backend_name") or "")

    if backend_name == "rex":
        _emit_osc_7501("working", label)
    if label:
        sys.stdout.write(f"[dark-factory] starting {label}\n")
        sys.stdout.flush()

    proc = None
    error_kind = ""
    error_msg = ""
    exit_code = 1
    total = 0
    now = time.monotonic()
    deadline = now + timeout_seconds
    idle_timeout = float(
        spec.get("idle_timeout_seconds") or min(300.0, timeout_seconds)
    )
    last_activity = now
    try:
        with (
            stdin_path.open("rb") as stdin_file,
            stdout_path.open("ab") as stdout_file,
            stderr_path.open("ab") as stderr_file,
            selectors.DefaultSelector() as selector,
        ):
            proc = subprocess.Popen(
                argv,
                stdin=stdin_file,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
            _atomic_write_json(pid_path, {"pid": proc.pid})
            assert proc.stdout is not None and proc.stderr is not None
            streams = {
                "stdout": (proc.stdout, stdout_file),
                "stderr": (proc.stderr, stderr_file),
            }
            for name, (pipe, _) in streams.items():
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            while selector.get_map() or proc.poll() is None:
                if cancel_path.exists():
                    error_kind = "cancelled"
                    error_msg = "command cancelled"
                    break
                cur = time.monotonic()
                remaining = deadline - cur
                if remaining <= 0:
                    error_kind = "timeout"
                    error_msg = f"command timed out after {timeout_seconds}s"
                    break
                if idle_timeout > 0 and cur - last_activity >= idle_timeout:
                    error_kind = "timeout"
                    error_msg = (
                        f"command stalled with no output for {int(idle_timeout)}s"
                    )
                    break
                for key, _ in selector.select(min(remaining, 0.1)):
                    data = os.read(key.fd, 65536)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    last_activity = time.monotonic()
                    total += len(data)
                    if total > max_output_bytes:
                        error_kind = "output_limit"
                        error_msg = "stdout/stderr exceeded output limit"
                        break
                    _, sink = streams[key.data]
                    sink.write(data)
                    sink.flush()
                    # Mirror redacted text to the multiplexer PTY for live observation.
                    preview = redact(data.decode("utf-8", errors="replace"), redactions)
                    target = sys.stdout if key.data == "stdout" else sys.stderr
                    try:
                        target.write(preview)
                        target.flush()
                    except OSError:
                        pass
                if error_kind:
                    break
            if not error_kind:
                exit_code = proc.wait()
    except Exception as exc:
        error_kind = "error"
        error_msg = redact(str(exc), redactions)
        exit_code = 1
    finally:
        if proc is not None:
            _kill_pgid(proc.pid)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()
        if backend_name == "rex":
            final_state = "done" if not error_kind and exit_code == 0 else "error"
            _emit_osc_7501(final_state, label, error_msg)
        _atomic_write_json(
            exit_path,
            {
                "exit_code": exit_code,
                "error_kind": error_kind,
                "error": error_msg,
            },
        )
    return 0 if not error_kind else exit_code


def supervise_via_multiplexer(
    *,
    backend_name: str,
    launch: Callable[[list[str], Path, str], BackendHandle],
    close: Callable[[BackendHandle], None],
    is_alive: Callable[[BackendHandle], bool],
    keep_open: bool,
    argv: list[str],
    stdin: bytes,
    timeout_seconds: float,
    cwd: Path,
    env: dict[str, str],
    max_output_bytes: int,
    should_stop: Callable[[], bool] | None = None,
    on_output: Callable[[str, bytes], None] | None = None,
    on_start: Callable[[int], None] | None = None,
    on_handle: Callable[[BackendHandle], None] | None = None,
    runtime_dir: Path | None = None,
    label: str | None = None,
    redactions: list[str] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run ``argv`` inside a multiplexer pane/block via the isolated runner shim."""
    if not argv or not all(isinstance(x, str) for x in argv):
        raise RunnerError("argv must be a non-empty list of strings")
    if timeout_seconds <= 0 or max_output_bytes <= 0:
        raise RunnerError("time and output limits must be positive")

    parent_dir = Path(runtime_dir) if runtime_dir else None
    if parent_dir:
        parent_dir.mkdir(parents=True, exist_ok=True)
    exchange = Path(tempfile.mkdtemp(prefix=f"mux-{backend_name}-", dir=parent_dir))
    os.chmod(exchange, 0o700)

    stdin_path = exchange / "stdin.bin"
    stdout_path = exchange / "stdout.log"
    stderr_path = exchange / "stderr.log"
    pid_path = exchange / "pid.json"
    exit_path = exchange / "exit.json"
    cancel_path = exchange / "cancel.flag"
    spec_path = exchange / "spec.json"

    stdin_path.write_bytes(stdin)
    stdout_path.touch()
    stderr_path.touch()
    spec_payload = {
        "argv": list(argv),
        "cwd": str(cwd),
        "env": dict(env),
        "stdin_path": str(stdin_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "pid_path": str(pid_path),
        "exit_path": str(exit_path),
        "cancel_path": str(cancel_path),
        "timeout_seconds": timeout_seconds,
        "max_output_bytes": max_output_bytes,
        "label": label or "",
        "backend_name": backend_name,
        "redactions": list(redactions or []),
    }
    fd = os.open(spec_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle_fd:
        json.dump(spec_payload, handle_fd)

    shim_argv = [
        sys.executable,
        "-m",
        "dark_factory.subprocess_backends._shim_main",
        str(spec_path),
    ]
    handle: BackendHandle | None = None
    child_pid: int | None = None
    chunks = {"stdout": bytearray(), "stderr": bytearray()}
    offsets = {"stdout": 0, "stderr": 0}
    total = 0

    def drain_streams() -> None:
        nonlocal total
        for name, path in (("stdout", stdout_path), ("stderr", stderr_path)):
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size <= offsets[name]:
                continue
            with path.open("rb") as fp:
                fp.seek(offsets[name])
                data = fp.read(size - offsets[name])
            if not data:
                continue
            offsets[name] += len(data)
            total += len(data)
            if total > max_output_bytes:
                cancel_path.touch()
                raise OutputLimitExceeded("stdout/stderr exceeded output limit")
            chunks[name].extend(data)
            if on_output:
                on_output(name, data)

    deadline = time.monotonic() + timeout_seconds
    last_liveness = time.monotonic()
    try:
        handle = launch(shim_argv, Path(cwd), label or f"df-{backend_name}")
        if on_handle:
            on_handle(handle)
        while True:
            if child_pid is None and pid_path.is_file():
                try:
                    info = json.loads(pid_path.read_text(encoding="utf-8"))
                    pid_val = info.get("pid")
                    if isinstance(pid_val, int) and pid_val > 0:
                        child_pid = pid_val
                        if on_start:
                            on_start(child_pid)
                except (OSError, ValueError):
                    pass
            drain_streams()
            if exit_path.is_file():
                drain_streams()
                outcome = json.loads(exit_path.read_text(encoding="utf-8"))
                kind = outcome.get("error_kind", "")
                if kind == "cancelled":
                    raise RunnerCancelled(outcome.get("error") or "command cancelled")
                if kind == "timeout":
                    raise RunnerTimeout(
                        outcome.get("error")
                        or f"command timed out after {timeout_seconds}s"
                    )
                if kind == "output_limit":
                    raise OutputLimitExceeded(
                        outcome.get("error") or "stdout/stderr exceeded output limit"
                    )
                if kind == "error":
                    raise RunnerError(outcome.get("error") or "wrapped command failed")
                return (
                    int(outcome.get("exit_code", 1)),
                    bytes(chunks["stdout"]),
                    bytes(chunks["stderr"]),
                )
            if should_stop and should_stop():
                cancel_path.touch()
                _kill_pgid(child_pid)
                raise RunnerCancelled("command cancelled")
            if time.monotonic() >= deadline:
                cancel_path.touch()
                _kill_pgid(child_pid)
                raise RunnerTimeout(f"command timed out after {timeout_seconds}s")
            now = time.monotonic()
            if now - last_liveness >= 1.0:
                last_liveness = now
                if handle and not is_alive(handle) and not exit_path.is_file():
                    raise RunnerError(
                        f"worker interrupted: {backend_name} target {handle.target_id} ended unexpectedly"
                    )
            time.sleep(0.05)
    finally:
        cancel_path.touch()
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass
        if child_pid is None and pid_path.is_file():
            try:
                child_pid = json.loads(pid_path.read_text(encoding="utf-8")).get("pid")
            except (OSError, ValueError):
                pass
        _kill_pgid(child_pid)
        if handle is not None and not keep_open:
            try:
                close(handle)
            except Exception:
                pass
        shutil.rmtree(exchange, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        sys.stderr.write("usage: shim <spec-path>\n")
        return 2
    return run_wrapped(Path(args[0]))


if __name__ == "__main__":
    raise SystemExit(main())
