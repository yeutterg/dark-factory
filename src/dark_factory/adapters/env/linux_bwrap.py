"""Synchronous Bubblewrap driver for a containerized Linux execution worker."""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import stat
from pathlib import Path

from dark_factory.execution.policy import (
    ALLOWED_TOOLCHAIN_ENV,
    validate_ro_bind_path,
)
from dark_factory.protected import protected_paths


def _owned_path(value: object, name: str) -> Path:
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError(f"{name} must be an absolute path")
    path = Path(value).resolve()
    if not path.is_dir() or path.is_symlink():
        raise ValueError(f"{name} must be an existing real directory")
    return path


def _relative_path(root: Path, value: object, name: str) -> Path:
    if not isinstance(value, str) or not value or value == ".":
        raise ValueError(f"invalid {name}")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"{name} escapes the workspace")
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"{name} escapes the workspace")
    return path


def _limits(policy: dict) -> dict[str, int]:
    limits = policy.get("limits", {})
    values = {"cpu": 1, "memory_mb": 512, "pids": 128}
    if not isinstance(limits, dict):
        raise ValueError("limits must be an object")
    for name in values:
        value = limits.get(name, values[name])
        if type(value) is not int or value < 1:
            raise ValueError("resource limits must be positive integers")
        values[name] = value
    return values


def _uid_thread_count() -> int:
    """Count total active threads owned by the current UID (RLIMIT_NPROC is per-UID on Linux)."""
    uid_prefix = f"Uid:\t{os.getuid()}\t"
    total = 0
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                text = (entry / "status").read_text()
            except OSError:
                continue
            if uid_prefix not in text:
                continue
            for line in text.splitlines():
                if line.startswith("Threads:"):
                    try:
                        total += int(line.split(":", 1)[1].strip())
                    except ValueError:
                        total += 1
                    break
    except OSError:
        return 1
    return max(1, total)


def apply_limits(policy: dict) -> None:
    """Process limits for everything the sandbox starts.

    The process count bounds a fork bomb; core dumps are off so a crash cannot
    write the sandbox's memory to disk. Memory and CPU are bounded by the
    container that hosts this driver (see compose.live.yaml): a per-process
    address-space cap would break the V8 and Go runtimes these CLIs use.
    """
    limits = _limits(policy)
    threads = _uid_thread_count()
    _, hard_limit = resource.getrlimit(resource.RLIMIT_NPROC)
    # On a shared desktop UID (dozens/thousands of host threads), other desktop
    # apps can spawn threads mid-run and trigger EAGAIN/SIGABRT inside V8/Bun if
    # RLIMIT_NPROC sits right above the snapshot count. Keep strict limits["pids"]
    # inside dedicated container UIDs, and add generous headroom on shared UIDs.
    headroom = max(limits["pids"], 8192) if threads > 64 else limits["pids"]
    desired = threads + headroom
    if hard_limit != resource.RLIM_INFINITY:
        desired = min(desired, hard_limit)
    nproc_limit = max(desired, limits["pids"])
    if hard_limit != resource.RLIM_INFINITY:
        nproc_limit = min(nproc_limit, hard_limit)
    resource.setrlimit(resource.RLIMIT_NPROC, (nproc_limit, nproc_limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def sandbox_command(policy: dict, command: list[str]) -> list[str]:
    workspace = _owned_path(policy.get("workspace"), "workspace")
    runtime = _owned_path(policy.get("runtime"), "runtime")
    if (
        workspace == runtime
        or workspace.is_relative_to(runtime)
        or runtime.is_relative_to(workspace)
    ):
        raise ValueError("workspace and runtime must be separate")
    if (
        not command
        or not isinstance(command[0], str)
        or not command[0]
        or not all(isinstance(item, str) for item in command[1:])
    ):
        raise ValueError("sandbox command executable must be a non-empty string")

    self_sandbox = policy.get("self_sandbox_binaries", [])
    if not isinstance(self_sandbox, list) or not all(
        isinstance(item, str) and item.startswith("/") for item in self_sandbox
    ):
        raise ValueError("self-sandbox binaries must be absolute paths")
    if command[0] in self_sandbox:
        binary = Path(command[0])
        binary_target = binary.resolve()
        mode = binary_target.stat()
        if (
            binary.name != "codex"
            or not binary_target.is_file()
            or mode.st_uid != 0
            or stat.S_IMODE(mode.st_mode) & 0o022
            or not os.access(binary_target, os.X_OK)
        ):
            raise ValueError(
                "self-sandbox Codex binary must be root-owned and immutable"
            )
        if command[1:] == ["--version"] or command[1:2] == ["exec"]:
            # Codex is a trusted pinned broker. Its own Linux Bubblewrap process is
            # the model-tool boundary; nesting it inside this Bubblewrap boundary
            # fails closed because the inner process cannot create its user map.
            return command
        raise ValueError("unsupported self-sandbox command")

    writable = policy.get("writable", [])
    protected = policy.get("protected", [])
    immutable = policy.get("immutable_runtime_files", [])
    if not all(isinstance(items, list) for items in (writable, protected, immutable)):
        raise ValueError("sandbox path policy must use lists")

    argv = [
        shutil.which("bwrap") or "/usr/bin/bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-uts",
        "--unshare-cgroup-try",
    ]
    if policy.get("network") is False:
        argv.append("--unshare-net")
    elif policy.get("network") is not True:
        raise ValueError("network policy must be boolean")
    else:
        resolv_conf = Path("/etc/resolv.conf").resolve()
        if resolv_conf.is_relative_to("/run") and resolv_conf.exists():
            argv += ["--ro-bind", str(resolv_conf), str(resolv_conf)]

    for system_path in ("/usr", "/etc"):
        if Path(system_path).is_dir():
            argv += ["--ro-bind", system_path, system_path]
    for link_target, source in (
        ("/bin", "usr/bin"),
        ("/sbin", "usr/sbin"),
        ("/lib", "usr/lib"),
        ("/lib64", "usr/lib64"),
    ):
        argv += ["--symlink", source, link_target]
    # A sized scratch space: a runaway write fills its own tmpfs, not the host.
    scratch = max(64, min(4096, _limits(policy)["memory_mb"] // 4)) * 1024 * 1024
    argv += [
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        str(scratch),
        "--tmpfs",
        "/tmp",
        "--dir",
        "/run",
        "--bind",
        str(runtime),
        str(runtime),
    ]

    workspace_mode = "--bind" if "." in writable else "--ro-bind"
    argv += [workspace_mode, str(workspace), str(workspace)]
    for value in writable:
        if value == ".":
            continue
        item_path = _relative_path(workspace, value, "writable path")
        if not item_path.exists():
            raise ValueError("writable path must exist")
        argv += ["--bind", str(item_path), str(item_path)]
    for value in protected_paths(protected):
        item_path = _relative_path(workspace, value, "protected path")
        if item_path.exists():
            argv += ["--ro-bind", str(item_path), str(item_path)]
    for value in immutable:
        item_path = _relative_path(runtime, value, "immutable runtime path")
        if not item_path.is_file():
            raise ValueError("immutable runtime input must exist")
        argv += ["--ro-bind", str(item_path), str(item_path)]
    ro_binds = policy.get("ro_binds", [])
    if not isinstance(ro_binds, list):
        raise ValueError("ro_binds must be a list")
    covered_ro = (Path("/usr"), Path("/etc"), workspace, runtime)
    bound_ro: set[Path] = set()
    for raw_bind in ro_binds:
        clean_bind = validate_ro_bind_path(raw_bind)
        target_path = Path(clean_bind)
        if not target_path.exists():
            continue
        resolved_bind = target_path.resolve()
        if any(resolved_bind.is_relative_to(root) for root in covered_ro):
            continue
        if target_path not in bound_ro:
            argv += ["--ro-bind", str(target_path), str(target_path)]
            bound_ro.add(target_path)
        if resolved_bind != target_path and resolved_bind not in bound_ro:
            argv += ["--ro-bind", str(resolved_bind), str(resolved_bind)]
            bound_ro.add(resolved_bind)

    executable = Path(command[0])
    if executable.is_absolute():
        covered_roots = (Path("/usr"), Path("/etc"), workspace, runtime)
        extra_roots: list[Path] = []
        # Check the un-resolved executable first (e.g. .venv/bin/python symlink -> /usr/bin/python3).
        if (
            executable.parent.name == "bin"
            and (executable.parent.parent / "pyvenv.cfg").is_file()
        ):
            venv_root = executable.parent.parent.resolve()
            if not any(venv_root.is_relative_to(root) for root in covered_roots):
                extra_roots.append(venv_root)
        resolved_executable = executable.resolve()
        if not any(resolved_executable.is_relative_to(root) for root in covered_roots):
            parent = resolved_executable.parent
            install_root = (
                parent.parent
                if parent.name == "bin" and (parent.parent / "pyvenv.cfg").is_file()
                else parent
            )
            if install_root.exists() and install_root not in extra_roots:
                extra_roots.append(install_root)
        for root_dir in extra_roots:
            argv += ["--ro-bind", str(root_dir), str(root_dir)]
        # If a bound virtualenv has an editable .pth pointing to a host `src` tree
        # and this workspace contains its own `src` tree, shadow the editable target
        # read-only with workspace/src so subprocess tests always import candidate code.
        workspace_src = workspace / "src"
        if workspace_src.is_dir():
            seen_editable: set[Path] = set()
            for root_dir in extra_roots:
                if not (root_dir / "pyvenv.cfg").is_file():
                    continue
                for pth in root_dir.glob("lib/python*/site-packages/*.pth"):
                    try:
                        lines = pth.read_text(encoding="utf-8").splitlines()
                    except OSError:
                        continue
                    for raw_line in lines:
                        entry = raw_line.strip()
                        if not entry or entry.startswith(("#", "import ")):
                            continue
                        target = Path(entry)
                        if (
                            target.is_absolute()
                            and target.name == "src"
                            and target not in seen_editable
                            and not any(target.is_relative_to(r) for r in covered_roots)
                        ):
                            seen_editable.add(target)
                            argv += [
                                "--ro-bind",
                                str(workspace_src),
                                str(target),
                            ]
    argv += ["--cap-drop", "ALL", "--chdir", str(workspace), "--", *command]
    return argv


BLOCKED_SANDBOX_ENV = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "DARK_FACTORY_OPERATOR_TOKEN",
        "DARK_FACTORY_WORKER_TOKEN",
        "DARK_FACTORY_CONTRIBUTOR_TOKEN",
        "DOCKER_HOST",
    }
)


def sanitized_sandbox_env(env: dict[str, str]) -> dict[str, str]:
    """Strip host controller/tracker/docker/signing variables before execing bwrap."""
    return {
        k: v
        for k, v in env.items()
        if k not in BLOCKED_SANDBOX_ENV and "SIGNING" not in k.upper()
    }


def sandbox_environment(policy: dict, base_env: dict[str, str]) -> dict[str, str]:
    """Build sanitized sandbox environment with validated toolchain paths/vars."""
    env = sanitized_sandbox_env(base_env)
    toolchain_env = policy.get("toolchain_env", {})
    if toolchain_env:
        if not isinstance(toolchain_env, dict):
            raise ValueError("toolchain_env must be an object")
        for key, value in toolchain_env.items():
            if (
                not isinstance(key, str)
                or key not in ALLOWED_TOOLCHAIN_ENV
                or not isinstance(value, str)
                or not value
                or "\n" in value
                or "\x00" in value
            ):
                raise ValueError(f"disallowed toolchain_env entry: {key!r}")
            env[key] = value
    if "CARGO_HOME" in env and "CARGO_TARGET_DIR" not in env and policy.get("runtime"):
        env["CARGO_TARGET_DIR"] = str(
            Path(policy["runtime"]).resolve() / "cargo-target"
        )
    extra_path = policy.get("extra_path", [])
    if extra_path:
        if not isinstance(extra_path, list) or any(
            not isinstance(p, str) or not p.startswith("/") or ":" in p or "\n" in p
            for p in extra_path
        ):
            raise ValueError("extra_path must be absolute directory paths")
        existing = [p for p in env.get("PATH", "").split(":") if p]
        merged = list(dict.fromkeys([*extra_path, *existing]))
        env["PATH"] = ":".join(merged)
    return env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--factory-policy", required=True)
    parser.add_argument("--operation", choices=("stop", "release"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    policy = json.loads(args.factory_policy)
    if not isinstance(policy, dict):
        raise ValueError("factory policy must be an object")
    if args.operation:
        # The driver owns no daemon resource: Bubblewrap replaces this process and
        # dies with it. CommandRunner synchronously terminates the whole process group.
        return 0
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    invocation = sandbox_command(policy, command)
    apply_limits(policy)
    os.execvpe(invocation[0], invocation, sandbox_environment(policy, dict(os.environ)))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
