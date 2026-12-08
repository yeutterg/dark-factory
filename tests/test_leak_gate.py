from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts" / "leak_gate.py"
FAKE_KEY = (
    "AKIA" + "ABCDEFGHIJKLMNOP"
)  # built at run time: no secret-shaped literal in the file
TERM = "zebra-codename"  # neutral stand-in for a private term


def run_gate(
    repo: Path,
    *args: str,
    deny: str | None = TERM,
    env_extra: dict[str, str] | None = None,
):
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    if deny is not None:
        denylist = repo.parent / "denylist.txt"
        denylist.write_text(f"# private\n{deny}\n!allowed-{TERM}\n")
        env["LEAK_DENYLIST_FILE"] = str(denylist)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(GATE), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    for cmd in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "a@example.com"],
        ["config", "user.name", "A"],
    ):
        subprocess.run(["git", *cmd], cwd=path, check=True)
    return path


def stage(repo: Path, name: str, text: str) -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    subprocess.run(["git", "add", name], cwd=repo, check=True)


def test_clean_staged_change_passes(repo: Path) -> None:
    stage(repo, "a.md", "plain text\n")
    done = run_gate(repo, "staged")
    assert done.returncode == 0, done.stdout + done.stderr


def test_private_term_in_staged_diff_fails_without_printing_it(repo: Path) -> None:
    stage(repo, "a.md", f"hello {TERM} world\n")
    done = run_gate(repo, "staged")
    assert done.returncode == 1
    assert "a.md:1" in done.stdout and "rule=denylist:2" in done.stdout
    assert TERM not in done.stdout + done.stderr


def test_term_is_case_insensitive_and_allow_marker_removes_text(repo: Path) -> None:
    stage(repo, "a.md", f"{TERM.upper()}\n")
    assert run_gate(repo, "staged").returncode == 1
    stage(repo, "a.md", f"allowed-{TERM}\n")
    assert run_gate(repo, "staged").returncode == 0


def test_commit_message_is_scanned(repo: Path, tmp_path: Path) -> None:
    msg = tmp_path / "MSG"
    msg.write_text(f"fix things for {TERM}\n# comment {TERM}\n")
    assert run_gate(repo, "message", str(msg)).returncode == 1
    msg.write_text("fix things\n# a comment line is ignored\n")
    assert run_gate(repo, "message", str(msg)).returncode == 0


def test_missing_denylist_fails_closed_but_builtin_only_works(repo: Path) -> None:
    stage(repo, "a.md", "plain\n")
    done = run_gate(repo, "staged", deny=None)
    assert done.returncode == 2 and "Refusing to pass" in done.stderr
    assert run_gate(repo, "--builtin-only", "staged", deny=None).returncode == 0


@pytest.mark.parametrize(
    "text, rule",
    [
        ("path /home/someoneelse/work/x\n", "local-home-path"),
        ("host box.tail1a2b3c.ts.net\n", "local-tailnet-host"),
        ("ip 100.101.102.103\n", "local-tailscale-ip"),
        ("mail person@somecompany.com\n", "email-address"),
        ("key = '" + FAKE_KEY + "'\n", "secret-aws-key"),
    ],
)
def test_builtin_rules(repo: Path, text: str, rule: str) -> None:
    stage(repo, "a.md", text)
    done = run_gate(repo, "--builtin-only", "staged", deny=None)
    assert done.returncode == 1 and f"rule={rule}" in done.stdout


def test_placeholders_are_fine(repo: Path) -> None:
    stage(
        repo,
        "a.md",
        "/home/<user>/x /Users/example/x me@example.com factory.example-tailnet.ts.net\n",
    )
    assert run_gate(repo, "--builtin-only", "staged", deny=None).returncode == 0


def test_forbidden_paths(repo: Path) -> None:
    stage(repo, ".env", "X=1\n")
    stage(repo, ".env.example", "X=\n")
    done = run_gate(repo, "--builtin-only", "staged", deny=None)
    assert done.returncode == 1
    assert "staged:.env rule=forbidden-path" in done.stdout
    assert ".env.example" not in done.stdout


def test_allow_file_silences_builtin_but_not_denylist(repo: Path) -> None:
    stage(repo, "t.py", f"x = '{FAKE_KEY}' # {TERM}\n")
    stage(repo, ".leak-gate-allow", "secret-aws-key ^t\\.py$\n")
    done = run_gate(repo, "staged")
    assert "secret-aws-key" not in done.stdout and "rule=denylist:2" in done.stdout


def test_range_scans_commits_and_messages(repo: Path) -> None:
    stage(repo, "a.md", "one\n")
    subprocess.run(["git", "commit", "-qm", "first"], cwd=repo, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    stage(repo, "b.md", f"{TERM}\n")
    subprocess.run(["git", "commit", "-qm", f"about {TERM}"], cwd=repo, check=True)
    done = run_gate(repo, "range", f"{base}..HEAD")
    assert done.returncode == 1
    assert "message" in done.stdout and "b.md:1" in done.stdout
    assert run_gate(repo, "range", "HEAD..HEAD").returncode == 0


def test_installed_hooks_block_commit_and_push(repo: Path, tmp_path: Path) -> None:
    installer = GATE.parent / "install-leak-gate"
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path / "home")}
    (repo / ".git" / "hooks" / "pre-commit").write_text(
        "#!/bin/sh\necho existing-hook-ran >&2\n"
    )
    (repo / ".git" / "hooks" / "pre-commit").chmod(0o755)
    subprocess.run(
        ["bash", str(installer), str(repo)], env=env, check=True, capture_output=True
    )
    assert (repo / ".git" / "hooks" / "pre-commit.pre-leak-gate").exists()
    denylist = tmp_path / "deny.txt"
    denylist.write_text(f"{TERM}\n")
    env["LEAK_DENYLIST_FILE"] = str(denylist)
    stage(repo, "a.md", f"{TERM}\n")
    bad = subprocess.run(
        ["git", "commit", "-qm", "x"], cwd=repo, env=env, capture_output=True, text=True
    )
    assert (
        bad.returncode != 0
        and "existing-hook-ran" in bad.stderr
        and TERM not in bad.stdout + bad.stderr
    )
    stage(repo, "a.md", "fine\n")
    ok = subprocess.run(
        ["git", "commit", "-qm", "fine"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr
    msg = subprocess.run(
        ["git", "commit", "--allow-empty", "-qm", f"about {TERM}"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )
    assert msg.returncode != 0


def test_a_private_term_in_a_file_name_is_not_printed(repo: Path) -> None:
    stage(repo, f"notes-{TERM}.md", "plain\n")
    done = run_gate(repo, "staged")
    assert done.returncode == 1 and "<private-path:" in done.stdout
    assert TERM not in done.stdout + done.stderr


def test_an_empty_database_file_is_still_rejected(repo: Path) -> None:
    (repo / "x.sqlite").write_bytes(b"")
    subprocess.run(["git", "add", "x.sqlite"], cwd=repo, check=True)
    done = run_gate(repo, "--builtin-only", "staged", deny=None)
    assert done.returncode == 1 and "forbidden-path" in done.stdout


def test_generated_profile_files_are_rejected_at_any_depth(repo: Path) -> None:
    stage(repo, "deep/org__repo/factory.toml", "x = 1\n")
    stage(repo, "deep/other.local.toml", "x = 1\n")
    done = run_gate(repo, "--builtin-only", "staged", deny=None)
    assert done.stdout.count("forbidden-path") == 2


def test_text_introduced_by_a_merge_is_scanned(repo: Path) -> None:
    stage(repo, "a.md", "one\n")
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "checkout", "-qb", "side"], cwd=repo, check=True)
    stage(repo, "side.md", "side\n")
    subprocess.run(["git", "commit", "-qm", "side"], cwd=repo, check=True)
    subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True)
    stage(repo, "main.md", "main\n")
    subprocess.run(["git", "commit", "-qm", "main"], cwd=repo, check=True)
    subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", "-q", "side"], cwd=repo, check=True
    )
    (repo / "a.md").write_text(f"one {TERM}\n")
    subprocess.run(["git", "add", "a.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "merge"], cwd=repo, check=True)
    done = run_gate(repo, "range", f"{base}..HEAD")
    assert done.returncode == 1 and "a.md" in done.stdout
