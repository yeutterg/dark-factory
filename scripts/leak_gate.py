#!/usr/bin/env python3
"""Leak gate for public repositories.

Scans what is about to be committed or pushed for private terms, secrets, hostnames, emails
and local paths. The list of private terms is NOT part of this repository: it is read from a
private file outside the repo (default ``~/.config/dark-factory/leak-denylist.txt``), from the
``LEAK_DENYLIST_FILE`` path, or from the ``LEAK_DENYLIST`` text (for CI secrets).

Output names the place and the rule only, never the matched text, so a failing run does not
copy a private term into a terminal log or a CI log.

    leak_gate.py staged              staged diff (pre-commit)
    leak_gate.py message FILE        commit message file (commit-msg)
    leak_gate.py push [REMOTE]       pre-push: reads ref updates on stdin, scans new commits
    leak_gate.py range BASE..HEAD    commits, messages and diff in a range
    leak_gate.py tree                every tracked file at the working tree
    leak_gate.py history             every commit on every ref

Exit status: 0 clean, 1 findings, 2 setup problem (for example no denylist: the gate fails closed).

Denylist file format, one entry per line: ``# comment``; ``regex`` (case-insensitive) is a private
term; ``!regex`` marks text that is allowed (removed from a line before scanning).
Repository file ``.leak-gate-allow``: lines of ``<rule> <path-regex>`` that silence a built-in
rule for matching paths (for example redaction test fixtures). It never silences denylist terms.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DENYLIST = "~/.config/dark-factory/leak-denylist.txt"
ZERO_SHA = "0" * 40
ALLOW_FILE = ".leak-gate-allow"

SECRET_RULES = {
    "secret-aws-key": r"AKIA[0-9A-Z]{16}",
    "secret-github-token": r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}",
    "secret-slack-token": r"xox[abprs]-[A-Za-z0-9-]{10,}",
    "secret-api-key": r"\bsk-(?:ant-|proj-|or-)?[A-Za-z0-9_-]{24,}",
    "secret-google-key": r"AIza[0-9A-Za-z_-]{30,}",
    "secret-private-key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "secret-jwt": r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}",
    "secret-bearer-literal": r"Bearer [A-Za-z0-9._~+/=-]{30,}",
    "secret-assignment": (
        r"(?i)\b(?:api[_-]?key|secret|token|password)\b\s*[:=]\s*[\"'][A-Za-z0-9_\-/+=]{20,}[\"']"
    ),
}
PLACEHOLDER_HOME = r"(?:<|\$|\{|\.\.\.|you\b|user\b|username\b|example|alice\b|bob\b|runner\b|me\b|name\b|someone\b)"
LOCAL_RULES = {
    "local-home-path": r"(?:/home|/Users)/(?!"
    + PLACEHOLDER_HOME
    + r")[A-Za-z0-9_][A-Za-z0-9_.-]*/",
    "local-mac-temp-path": r"/var/folders/[a-z0-9]{2}/[a-z0-9_]{20,}",
    "local-tailscale-ip": r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
}
TAILNET_HOST = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)*)\.ts\.net\b", re.I)
EMAIL = re.compile(
    r"\b[A-Za-z0-9._%+-]{2,}@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|net|org|io|dev|co|ai|app|us|edu|gov|me|xyz))\b",
    re.I,
)
EMAIL_OK_SUFFIXES = (
    "example.com",
    "example.org",
    "example.net",
    "noreply.github.com",
    "github.com",
    "anthropic.com",
)
FORBIDDEN_PATH = re.compile(
    r"(?:^|/)(?:\.env(?:\.[^/]*)?|tokens\.env|machine\.toml|[^/]*\.local\.toml"
    r"|leak-denylist[^/]*|[^/]*__[^/]*/(?:factory|worker)\.toml"
    r"|[^/]*\.(?:sqlite|sqlite3|db)(?:-wal|-shm)?|[^/]*\.pem|[^/]*\.p12"
    r"|state|states|work-items|mirrors)(?:/|$)"
)
ALLOWED_PATH = re.compile(r"(?:^|/)\.env\.example$")
BINARY_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".pdf",
    ".mp4",
    ".mov",
    ".zip",
)


@dataclass(frozen=True)
class Finding:
    where: str
    rule: str

    def __str__(self) -> str:
        return f"LEAK {self.where} rule={self.rule}"


class SetupError(Exception):
    pass


class Rules:
    def __init__(
        self, deny: list[tuple[str, re.Pattern[str]]], keep: list[re.Pattern[str]]
    ):
        self.deny = deny
        self.keep = keep


def load_rules(builtin_only: bool) -> Rules:
    if builtin_only:
        return Rules([], [])
    text = os.environ.get("LEAK_DENYLIST", "")
    source = "LEAK_DENYLIST"
    if not text:
        path = Path(os.environ.get("LEAK_DENYLIST_FILE", DEFAULT_DENYLIST)).expanduser()
        source = str(path)
        if path.is_file():
            text = path.read_text(errors="replace")
    deny: list[tuple[str, re.Pattern[str]]] = []
    keep: list[re.Pattern[str]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            if line.startswith("!"):
                keep.append(re.compile(line[1:], re.I))
            else:
                deny.append((f"denylist:{number}", re.compile(line, re.I)))
        except re.error as exc:
            raise SetupError(
                f"leak-gate: invalid regex on denylist line {number}: {exc}"
            ) from exc
    if not deny:
        raise SetupError(
            "leak-gate: no private denylist found (looked at LEAK_DENYLIST and "
            f"{source}). Refusing to pass. Create the file outside the repo, or use "
            "--builtin-only for the generic rules only."
        )
    return Rules(deny, keep)


def parse_allow(text: str) -> list[tuple[str, re.Pattern[str]]]:
    allow: list[tuple[str, re.Pattern[str]]] = []
    for raw in text.splitlines():
        parts = raw.split(None, 1)
        if len(parts) == 2 and not parts[0].startswith("#"):
            allow.append((parts[0], re.compile(parts[1].strip())))
    return allow


def load_allow(root: Path) -> list[tuple[str, re.Pattern[str]]]:
    path = root / ALLOW_FILE
    return parse_allow(path.read_text()) if path.is_file() else []


class Scanner:
    def __init__(self, rules: Rules, allow: list[tuple[str, re.Pattern[str]]]):
        self.rules = rules
        self.allow = allow
        self.findings: set[Finding] = set()
        self.warnings: set[str] = set()
        self._builtin = {**SECRET_RULES, **LOCAL_RULES}
        self._builtin_re = {k: re.compile(v) for k, v in self._builtin.items()}

    def _allowed(self, rule: str, path: str) -> bool:
        return any(r == rule and p.search(path) for r, p in self.allow)

    def shown(self, path: str) -> str:
        """The path for output; a path that itself matches the denylist is never printed."""
        if any(pat.search(path) for _, pat in self.rules.deny):
            return (
                "<private-path:" + hashlib.sha256(path.encode()).hexdigest()[:8] + ">"
            )
        return path

    def _add(self, where: str, rule: str, path: str = "") -> None:
        if rule.startswith("denylist:") or not self._allowed(rule, path):
            self.findings.add(Finding(where, rule))

    def line(self, where: str, text: str, path: str = "") -> None:
        for pat in self.rules.keep:
            text = pat.sub("", text)
        for name, pat in self.rules.deny:
            if pat.search(text):
                self._add(where, name, path)
        for name, rx in self._builtin_re.items():
            if rx.search(text):
                self._add(where, name, path)
        for m in TAILNET_HOST.finditer(text):
            if "example" not in m.group(1).lower():
                self._add(where, "local-tailnet-host", path)
        for m in EMAIL.finditer(text):
            if not m.group(1).lower().endswith(EMAIL_OK_SUFFIXES):
                self._add(where, "email-address", path)

    def path(self, label: str, path: str) -> None:
        where = f"{label}:{self.shown(path)}"
        for name, pat in self.rules.deny:
            if pat.search(path):
                self._add(where, name + "(path)", path)
        if FORBIDDEN_PATH.search(path) and not ALLOWED_PATH.search(path):
            self._add(where, "forbidden-path", path)
        if path.lower().endswith(BINARY_SUFFIXES):
            self.warnings.add(f"WARN {where} binary file, review it by eye")

    def text(self, where: str, text: str, path: str = "") -> None:
        for number, row in enumerate(text.splitlines(), 1):
            self.line(f"{where}:{number}", row, path)


def git(*args: str, root: Path | None = None, check: bool = True) -> str:
    done = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        errors="replace",
        cwd=root,
        check=False,
    )
    if check and done.returncode != 0:
        raise SetupError(
            f"leak-gate: git {' '.join(args[:2])} failed: {done.stderr.strip()[:200]}"
        )
    return done.stdout


def toplevel() -> Path:
    return Path(git("rev-parse", "--show-toplevel").strip())


# Fixed flags so a user's diff.* settings (mnemonic prefixes, renames, external drivers) cannot
# change what is scanned. -m also shows what a merge commit itself introduced.
DIFF_FLAGS = [
    "-U0",
    "--no-color",
    "--no-ext-diff",
    "--no-renames",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--diff-filter=ACMR",
]


def scan_diff(scanner: Scanner, label: str, diff: str) -> None:
    path = ""
    new_line = 0
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = row[4:].removeprefix("b/") if row != "+++ /dev/null" else ""
        elif row.startswith("@@"):
            m = re.search(r"\+(\d+)", row)
            new_line = int(m.group(1)) - 1 if m else 0
        elif row.startswith("+") and not row.startswith("+++"):
            new_line += 1
            scanner.line(f"{label}:{scanner.shown(path)}:{new_line}", row[1:], path)
        elif row.startswith("Binary files") and "differ" in row:
            scanner.warnings.add(f"WARN {label} binary change, review it by eye")


def scan_names(scanner: Scanner, label: str, names: list[str]) -> None:
    """Check file names on their own: a staged database or a pure rename has no text patch."""
    for name in names:
        if name:
            scanner.path(label, name)


def scan_commits(scanner: Scanner, revs: list[str]) -> None:
    log = git("log", "--format=%H%x1f%B%x1e", *revs)
    for record in log.split("\x1e"):
        if not record.strip():
            continue
        sha, _, body = record.strip("\n").partition("\x1f")
        scanner.text(f"commit {sha[:8]} message", body)
    listing = git(
        "log", "-m", "--name-only", *DIFF_FLAGS[2:], "--format=@@COMMIT %H", *revs
    )
    sha = ""
    for row in listing.splitlines():
        if row.startswith("@@COMMIT "):
            sha = row.split()[1]
        elif row.strip():
            scanner.path(f"commit {sha[:8]}", row)
    diff = git("log", "-m", "-p", *DIFF_FLAGS, "--format=@@COMMIT %H", *revs)
    sha = ""
    chunk: list[str] = []

    def flush() -> None:
        if chunk:
            scan_diff(scanner, f"commit {sha[:8]}", "\n".join(chunk))

    for row in diff.splitlines():
        if row.startswith("@@COMMIT "):
            flush()
            sha, chunk = row.split()[1], []
        else:
            chunk.append(row)
    flush()


def mode_staged(scanner: Scanner) -> None:
    names = git("diff", "--cached", "--name-only", "-z", *DIFF_FLAGS[2:]).split("\0")
    scan_names(scanner, "staged", names)
    scan_diff(scanner, "staged", git("diff", "--cached", *DIFF_FLAGS))


def mode_message(scanner: Scanner, file: str) -> None:
    lines = [
        ln
        for ln in Path(file).read_text(errors="replace").splitlines()
        if not ln.startswith("#")
    ]
    scanner.text("commit message", "\n".join(lines))


def mode_push(scanner: Scanner, remote: str | None) -> None:
    for raw in sys.stdin.read().splitlines():
        parts = raw.split()
        if len(parts) < 4:
            continue
        _, local_sha, _, remote_sha = parts[:4]
        if local_sha == ZERO_SHA:
            continue
        if remote_sha != ZERO_SHA:
            revs = [f"{remote_sha}..{local_sha}"]
        elif remote:
            revs = [local_sha, "--not", f"--remotes={remote}"]
        else:
            revs = [local_sha, "--not", "--remotes"]
        # Use the exceptions file of the commits being pushed, not of the checked-out branch.
        scanner.allow = parse_allow(
            git("show", f"{local_sha}:{ALLOW_FILE}", check=False)
        )
        scan_commits(scanner, revs)


def mode_tree(scanner: Scanner, root: Path) -> None:
    names = git("ls-files", "-z", root=root).split("\0")
    for name in filter(None, names):
        scanner.path("tree", name)
        file = root / name
        if not file.is_file() or file.is_symlink():
            continue
        data = file.read_bytes()
        if b"\0" in data[:4096]:
            continue
        scanner.text(f"tree:{scanner.shown(name)}", data.decode(errors="replace"), name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Leak gate for public repositories")
    parser.add_argument(
        "--builtin-only", action="store_true", help="skip the private denylist"
    )
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("staged")
    p_msg = sub.add_parser("message")
    p_msg.add_argument("file")
    p_push = sub.add_parser("push")
    p_push.add_argument("remote", nargs="?")
    p_range = sub.add_parser("range")
    p_range.add_argument("range")
    sub.add_parser("tree")
    sub.add_parser("history")
    args = parser.parse_args(argv)
    try:
        root = toplevel()
        scanner = Scanner(load_rules(args.builtin_only), load_allow(root))
        if args.mode == "staged":
            mode_staged(scanner)
        elif args.mode == "message":
            mode_message(scanner, args.file)
        elif args.mode == "push":
            mode_push(scanner, args.remote)
        elif args.mode == "range":
            scan_commits(scanner, [args.range])
        elif args.mode == "tree":
            mode_tree(scanner, root)
        else:
            scan_commits(scanner, ["--all"])
    except SetupError as exc:
        print(exc, file=sys.stderr)
        return 2
    for warning in sorted(scanner.warnings):
        print(warning)
    for finding in sorted(scanner.findings, key=lambda f: (f.where, f.rule)):
        print(finding)
    if scanner.findings:
        print(
            f"leak-gate: {len(scanner.findings)} finding(s). Rule names point at the private "
            "denylist line or a built-in rule; the matched text is not printed.",
            file=sys.stderr,
        )
        return 1
    print("leak-gate: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
