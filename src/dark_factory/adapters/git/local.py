"""Owned Git inputs and candidate capture; no code-host privileges."""

from __future__ import annotations

import functools
import hashlib
import os
import platform
import shutil
import subprocess
from pathlib import Path

from dark_factory.protected import protected_paths


@functools.cache
def git_binary() -> str:
    """The system Git, bypassing macOS's /usr/bin/git xcrun shim.

    The shim re-resolves the developer directory on every call; under the stripped
    environment below that lookup is uncached and costs about a second per call.
    """
    if platform.system() == "Darwin" and Path("/usr/bin/xcrun").exists():
        found = subprocess.run(
            ["/usr/bin/xcrun", "--find", "git"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout.strip()
        if found and Path(found).is_absolute() and os.access(found, os.X_OK):
            return found
    return "/usr/bin/git"


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.defpath,
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Dark Factory",
        "GIT_AUTHOR_EMAIL": "factory@localhost",
        "GIT_COMMITTER_NAME": "Dark Factory",
        "GIT_COMMITTER_EMAIL": "factory@localhost",
    }
    proc = subprocess.run(
        [
            git_binary(),
            "-c",
            f"safe.directory={cwd.resolve()}",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            *args,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=120,
    )
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode(errors="replace")[-2000:])
    return proc.stdout.decode().strip()


def pin(source: Path, revision: str) -> str:
    commit = git(source, "rev-parse", "--verify", revision + "^{commit}")
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise ValueError("expected exact Git commit")
    # Submodules require a pinned recursive input contract beyond bootstrap.
    if "160000 " in git(source, "ls-tree", "-r", commit):
        raise ValueError("submodules are unsupported in bootstrap")
    return commit


def clone(source: Path, destination: Path, commit: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Only shallow-fetch from a full-history mirror/checkout. If `source` is
    # already shallow (e.g. an archived candidate workspace with base -> candidate
    # commits), preserve its shallow chain so `capture(..., base)` can still diff
    # against `base`.
    source_is_shallow = (source / ".git" / "shallow").exists() or (
        source / "shallow"
    ).exists()
    shallow_ok = False
    if not source_is_shallow:
        destination.mkdir(parents=True, exist_ok=True)
        try:
            git(destination, "init", "--quiet")
            git(
                destination,
                "fetch",
                "--no-tags",
                "--depth",
                "1",
                source.resolve().as_uri(),
                commit,
            )
            git(destination, "checkout", "--detach", "FETCH_HEAD")
            shallow_ok = git(destination, "rev-parse", "HEAD") == commit
        except RuntimeError:
            shallow_ok = False
    if not shallow_ok:
        shutil.rmtree(destination, ignore_errors=True)
        clone_flag = "--no-hardlinks" if source_is_shallow else "--no-local"
        git(
            destination.parent,
            "clone",
            clone_flag,
            "--no-checkout",
            "--",
            str(source),
            str(destination),
        )
        git(destination, "checkout", "--detach", commit)
        git(destination, "remote", "remove", "origin")
    if (destination / ".gitmodules").exists():
        raise ValueError("submodule sources are unsupported")


def within(path: str, allowed: list[str]) -> bool:
    return any(
        path == prefix or path.startswith(prefix.rstrip("/") + "/")
        for prefix in allowed
    )


def format_commit_message(title: str, bullets: list[str] | None = None) -> str:
    """Build a descriptive commit message with a short plain-English bulleted summary."""
    subject = " ".join((title or "").split()).strip()
    if not subject:
        subject = "Apply approved changes"
    if len(subject) > 72:
        subject = subject[:69].rstrip() + "..."
    clean_bullets: list[str] = []
    for raw in bullets or []:
        text = " ".join(str(raw).split()).strip().lstrip("-*• ").strip()
        if text and text not in clean_bullets:
            clean_bullets.append(text[:180])
        if len(clean_bullets) >= 4:
            break
    if not clean_bullets:
        return subject
    body = "\n".join(f"- {line}" for line in clean_bullets)
    return f"{subject}\n\n{body}"


def _read_commits(workspace: Path, base: str, head: str) -> list[dict[str, str]]:
    """Return oldest-to-newest commit metadata for ``base..head``."""
    raw = git(
        workspace,
        "log",
        "--reverse",
        "--format=%H%x1f%s%x1f%b%x1e",
        f"{base}..{head}",
    )
    commits: list[dict[str, str]] = []
    for record in raw.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        parts = record.split("\x1f", 2)
        if len(parts) < 2 or not parts[0]:
            continue
        sha = parts[0].strip()
        subject = parts[1].strip()
        body = parts[2].strip() if len(parts) > 2 else ""
        commits.append(
            {
                "sha": sha,
                "short_sha": sha[:7],
                "subject": subject,
                "body": body,
            }
        )
    return commits


def capture(
    workspace: Path,
    base: str,
    allowed: list[str],
    protected: list[str],
    limits: dict | None = None,
    commit_message: str | None = None,
) -> dict:
    # Verify candidate history still descends from the approved base commit.
    try:
        git(workspace, "merge-base", "--is-ancestor", base, "HEAD")
        descends = True
    except RuntimeError:
        descends = False

    # Capture all files, including ignored files: unknown generated output is not silently lost.
    git(
        workspace,
        "add",
        "--all",
        "--force",
        "--",
        ".",
        ":!**/__pycache__/**",
        ":!*.pyc",
        ":!*.pyo",
        ":!.pytest_cache/**",
        ":!.mypy_cache/**",
        ":!.ruff_cache/**",
    )
    names = git(
        workspace, "diff", "--cached", "--no-renames", "--name-only", "-z", base
    ).split("\0")
    names = [name for name in names if name]

    # Check scope across both the net diff and every intermediate commit in base..HEAD
    # so an earlier commit cannot touch a protected or out-of-scope file and revert it.
    inspected_paths = set(names)
    if descends:
        for entry in git(
            workspace,
            "log",
            "--format=",
            "--name-only",
            "--no-renames",
            "-z",
            f"{base}..HEAD",
        ).split("\0"):
            if entry:
                inspected_paths.add(entry)
    flags = [
        name
        for name in sorted(inspected_paths)
        if not within(name, allowed) or within(name, protected_paths(protected))
    ]
    if not descends:
        flags.append("history-rewrite: candidate does not descend from base")
    if limits:
        # A diff beyond the approved size is a scope violation: no repair is offered.
        if len(names) > limits["max_files"]:
            flags.append(f"diff-size: {len(names)} files exceeds {limits['max_files']}")
        changed = 0
        for line in git(
            workspace, "diff", "--cached", "--no-renames", "--numstat", base
        ).splitlines():
            added, removed, _ = (line.split("\t") + ["0", "0", ""])[:3]
            changed += (int(added) if added.isdigit() else 0) + (
                int(removed) if removed.isdigit() else 0
            )
        if changed > limits["max_changed_lines"]:
            flags.append(
                f"diff-size: {changed} changed lines exceeds {limits['max_changed_lines']}"
            )
    # Symlinks are preserved in archives but cannot become accepted candidate input.
    for entry in git(workspace, "ls-files", "--stage").splitlines():
        if entry.startswith("120000 "):
            flags.append(entry.split("\t", 1)[-1])
    if descends:
        for line in git(
            workspace, "log", "--raw", "--no-abbrev", "--format=", f"{base}..HEAD"
        ).splitlines():
            if line.startswith(":") and " 120000 " in line:
                flags.append(line.split("\t", 1)[-1])

    existing_commits = (
        int(git(workspace, "rev-list", "--count", f"{base}..HEAD") or "0")
        if descends
        else 0
    )
    has_staged = bool(git(workspace, "diff", "--cached", "--name-only"))
    if existing_commits == 0 or has_staged:
        message = (commit_message or "").strip() or format_commit_message(
            "Apply approved changes",
            ["Captured verified updates for this change."],
        )
        git(workspace, "commit", "--allow-empty", "-m", message)
    commit = git(workspace, "rev-parse", "HEAD")
    diff = git(workspace, "diff", "--binary", base, commit)
    commits = _read_commits(workspace, base, commit) if descends else []
    return {
        "base": base,
        "commit": commit,
        "commits": commits,
        "changed_paths": names,
        "scope_violations": sorted(set(flags)),
        "diff": diff,
        "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
    }


def fixture(root: Path) -> dict:
    """A real Git repo for the explicit fake-harness demonstration only."""
    source = root / "fixture-source"
    if not source.exists():
        source.mkdir(parents=True)
        git(source, "init", "-b", "main")
        (source / "message.py").write_text('def message():\n    return "pending"\n')
        (source / "verify.py").write_text(
            'from message import message\nassert message() == "ready", "message must be ready"\n'
        )
        (source / "AGENTS.md").write_text(
            "Keep the message API and verification contract.\n"
        )
        git(source, "add", ".")
        git(source, "commit", "-m", "Qualification fixture")
    return {
        "path": str(source),
        "revision": "HEAD",
        "checks": ["fixture-check"],
        "allowed_paths": ["message.py"],
        "protected_paths": ["verify.py", "AGENTS.md"],
        "manual_acceptance": ["Inspect candidate diff"],
    }
