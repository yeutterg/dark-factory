"""Generate per-repository factory profiles with strong, safe defaults."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from dark_factory.adapters.env import linux_bwrap
from dark_factory.adapters.git.github import default_remote_url

_HARNESS_DEFAULTS: dict[str, dict[str, Any]] = {
    "codex": {
        "model": "gpt-5.3-codex",
        "account_kind": "subscription",
        "provider": "chatgpt-subscription",
        "endpoint": "https://chatgpt.com/backend-api",
        "auth_env": "CODEX_AUTH_JSON",
        "version_fallback": "codex-cli 0.1.0",
        "self_sandbox": True,
    },
    "claude": {
        "model": "claude-sonnet-4-5",
        "account_kind": "subscription",
        "provider": "claude-subscription",
        "endpoint": "https://api.anthropic.com",
        "auth_env": "CLAUDE_OAUTH_TOKEN",
        "version_fallback": "claude-code 2.0.0",
        "self_sandbox": False,
    },
    "agy": {
        "model": "gemini-3-pro",
        "account_kind": "api",
        "provider": "google-antigravity",
        "endpoint": "https://generativelanguage.googleapis.com",
        "auth_env": "GEMINI_API_KEY",
        "version_fallback": "agy 1.0.0",
        "self_sandbox": False,
    },
    "pi": {
        "model": "gpt-4o",
        "account_kind": "api",
        "provider": "openai",
        "endpoint": "https://api.openai.com/v1",
        "auth_env": "OPENAI_API_KEY",
        "version_fallback": "pi 1.0.0",
        "self_sandbox": False,
    },
}


def _safe_slug(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", repo).strip("._-") or "repo"


def _detect_version(binary: str, fallback: str) -> str:
    try:
        proc = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        line = (proc.stdout or proc.stderr or "").strip().splitlines()
        if line and line[0].strip():
            return line[0].strip()[:80]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return fallback


def _detect_harness(preferred: str = "") -> tuple[str, str]:
    order = (
        [preferred]
        if preferred in _HARNESS_DEFAULTS
        else ["codex", "claude", "agy", "pi"]
    )
    for name in order:
        exe = shutil.which(name)
        if exe:
            return name, exe
    chosen = preferred if preferred in _HARNESS_DEFAULTS else "codex"
    return chosen, shutil.which(chosen) or chosen


def _detect_backend(preferred: str = "") -> str:
    if preferred in {"rex", "herdr", "direct"}:
        return preferred
    if shutil.which("rex"):
        return "rex"
    if shutil.which("herdr"):
        return "herdr"
    return "direct"


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(_toml_str(item) for item in items) + "]"


def build_profile_toml(
    repo: str,
    *,
    checkout_path: Path | None = None,
    remote_url: str = "",
    state_dir: Path,
    api_port: int = 8745,
    backend: str = "",
    rex_session: str = "Dark Factory",
    harness: str = "",
    allowed_paths: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Render a validated per-repository factory.toml string and summary metadata."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("repo must be in owner/name format")
    if checkout_path is not None and remote_url:
        raise ValueError("specify at most one of checkout_path or remote_url")
    resolved_remote = (
        ""
        if checkout_path is not None
        else (remote_url.strip() or default_remote_url(repo))
    )

    slug = _safe_slug(repo)
    project_id = re.sub(r"[^a-z0-9-]+", "-", repo.lower()).strip("-")[:48] or "factory"
    chosen_backend = _detect_backend(backend)
    chosen_harness, harness_bin = _detect_harness(harness)
    hinfo = _HARNESS_DEFAULTS[chosen_harness]
    harness_version = _detect_version(harness_bin, str(hinfo["version_fallback"]))
    project_prefix = project_id.upper().replace("-", "_")
    auth_env = f"{project_prefix}_{hinfo['auth_env']}"
    worker_token_env = f"{project_prefix}_WORKER_TOKEN"

    driver_path = Path(linux_bwrap.__file__).resolve()
    driver_sha = hashlib.sha256(driver_path.read_bytes()).hexdigest()
    self_sandbox_bins = [harness_bin] if hinfo["self_sandbox"] else []
    writable = allowed_paths if allowed_paths else ["src", "tests"]

    rex_bin = shutil.which("rex") or "rex"
    herdr_bin = shutil.which("herdr") or "herdr"

    lines = [
        f"# Isolated Dark Factory profile for {repo} (keep untracked outside the repo).",
        "schema_version = 1",
        f"repositories = [{_toml_str(repo)}]",
        'skills = ["@archive-before-delete", "@redesign"]',
        "date_exceptions = []",
        "",
        "[project]",
        f"id = {_toml_str(project_id)}",
        f"name = {_toml_str(repo.split('/', 1)[1])}",
        f"state_dir = {_toml_str(str(state_dir))}",
        "",
        "[labels]",
        'selected = "factory"',
        'iteration = "sprint"',
        "",
        "[geography_policy]",
        'blocked_regions = ["CN", "CHINA", "PRC"]',
        "",
        "[budgets]",
        "root_cents = 1500",
        "planning_cents = 300",
        "account_cents = 5000",
        "",
        "[runtime]",
        'operator_token_env = "DF_OPERATOR_TOKEN"',
        'contributor_token_env = "DF_CONTRIBUTOR_TOKEN"',
        'api_host = "127.0.0.1"',
        f"api_port = {int(api_port)}",
        "default_timeout_seconds = 1800",
        "max_output_bytes = 2000000",
        "",
        "[continuation]",
        "max_resumes = 2",
        "max_repairs = 1",
        "",
        "[[windows]]",
        'days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]',
        'start = "00:00"',
        'end = "23:59"',
        'timezone = "America/Los_Angeles"',
        "",
        "[execution.subprocess]",
        f"backend = {_toml_str(chosen_backend)}",
        'scope = "attempts"',
        "keep_open = false",
        "",
        "[execution.subprocess.rex]",
        f"binary = {_toml_str(rex_bin)}",
        f"session = {_toml_str(rex_session)}",
        'server = ""',
        "autostart = true",
        "",
        "[execution.subprocess.herdr]",
        f"binary = {_toml_str(herdr_bin)}",
        'session = "dark-factory"',
        'workspace = "dark-factory"',
        "",
        "[completion_review]",
        "enabled = true",
        "max_continuations = 2",
        "max_plan_chars = 3000",
        "max_diff_chars = 6000",
        "max_output_chars = 2000",
        "max_output_tokens = 256",
        "",
        "[improvement]",
        "enabled = false",
        f"repository = {_toml_str(repo)}",
        "",
        "[remediation]",
        "enabled = false",
        "",
        f"[sources.{_toml_str(repo)}]",
        (
            f"path = {_toml_str(str(checkout_path))}"
            if checkout_path is not None
            else f"remote = {_toml_str(resolved_remote)}"
        ),
        'revision = "main"',
        f"allowed_paths = {_toml_list(writable)}",
        'protected_paths = ["factory", ".github", ".factory-skill"]',
        'checks = ["repo-check"]',
        "",
        "[environments.local-bwrap]",
        'kind = "command"',
        'qualification = "local-bwrap-v1"',
        f"argv = {_toml_list([sys.executable, '-m', 'dark_factory.adapters.env.linux_bwrap'])}",
        'region = "US"',
        'geography_evidence = "Local Linux workstation in US."',
        "cpu = 2",
        "memory_mb = 4096",
        "pids = 512",
        f"harness_binaries = {{ {chosen_harness} = {_toml_str(harness_bin)} }}",
        f"self_sandbox_binaries = {_toml_list(self_sandbox_bins)}",
        f"driver_files = {{ {_toml_str(str(driver_path))} = {_toml_str(driver_sha)} }}",
        "",
        "[workers.local-worker]",
        f"token_env = {_toml_str(worker_token_env)}",
        'environments = ["local-bwrap"]',
        "lease_seconds = 120",
        "",
        "[role_routes]",
    ]
    for role in ("planner", "critic", "coder", "reviewer"):
        lines.append(f"{role} = {_toml_str(f'{chosen_harness}-{role}')}")
    lines.append("")

    for role in ("planner", "critic", "coder", "reviewer"):
        lines.extend(
            [
                f"[routes.{chosen_harness}-{role}]",
                f"project_id = {_toml_str(project_id)}",
                f"account_kind = {_toml_str(str(hinfo['account_kind']))}",
                'environment = "local-bwrap"',
                f"model = {_toml_str(str(hinfo['model']))}",
                f"harness = {_toml_str(chosen_harness)}",
                f"harness_version = {_toml_str(harness_version)}",
                f"provider = {_toml_str(str(hinfo['provider']))}",
                f"endpoint = {_toml_str(str(hinfo['endpoint']))}",
                f"billing_account = {_toml_str(slug)}",
                'region = "US"',
                'geography_evidence = "Operator-configured US workstation route."',
                f"auth_env = {_toml_str(auth_env)}",
                'evidence_kind = "live"',
                f"role = {_toml_str(role)}",
                'effort = "high"',
                "max_cents = 300",
                "",
            ]
        )

    lines.extend(
        [
            "[commands.tracking]",
            'argv = ["dark-factory", "adapter", "github-tracking"]',
            "timeout_seconds = 30",
            "",
            "[commands.code_host]",
            'argv = ["dark-factory", "adapter", "github-codehost"]',
            "timeout_seconds = 30",
            "",
            "[commands.repo-check]",
            'argv = ["pytest", "-q"]',
            "timeout_seconds = 300",
            "",
        ]
    )

    meta = {
        "repo": repo,
        "slug": slug,
        "source_mode": "local" if checkout_path is not None else "remote",
        "remote": resolved_remote,
        "backend": chosen_backend,
        "rex_session": rex_session,
        "harness": chosen_harness,
        "harness_binary": harness_bin,
        "auth_env": auth_env,
        "worker_token_env": worker_token_env,
        "api_port": int(api_port),
    }
    return "\n".join(lines), meta


def _write_tokens_file(
    tokens_path: Path, worker_token_env: str, *, force: bool
) -> Path:
    """Create a mode-0600 internal handshake tokens file if absent."""
    if tokens_path.exists() and not force:
        return tokens_path
    tokens_path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "# Auto-generated local Dark Factory handshake tokens (never commit).\n"
        f"DF_OPERATOR_TOKEN={secrets.token_hex(24)}\n"
        f"DF_CONTRIBUTOR_TOKEN={secrets.token_hex(24)}\n"
        f"{worker_token_env}={secrets.token_hex(24)}\n"
    )
    fd = os.open(tokens_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        fp.write(body)
    os.chmod(tokens_path, 0o600)
    return tokens_path


def init_profile(
    repo: str,
    *,
    checkout_path: Path | None = None,
    remote_url: str = "",
    output_path: Path | None = None,
    state_dir: Path | None = None,
    api_port: int = 8745,
    backend: str = "",
    rex_session: str = "Dark Factory",
    harness: str = "",
    allowed_paths: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Write an isolated factory.toml + mode-0600 tokens.env with strong defaults."""
    slug = _safe_slug(repo)
    repo_name = repo.split("/", 1)[1] if "/" in repo else slug
    resolved_checkout = (
        Path(checkout_path).expanduser().resolve() if checkout_path else None
    )
    resolved_state = (
        Path(state_dir).expanduser().resolve()
        if state_dir
        else (Path.home() / ".local" / "state" / "dark-factory" / slug).resolve()
    )
    resolved_output = (
        Path(output_path).expanduser().resolve()
        if output_path
        else (
            Path.home() / ".config" / "dark-factory" / slug / "factory.toml"
        ).resolve()
    )
    if resolved_output.exists() and not force:
        raise FileExistsError(
            f"profile already exists at {resolved_output} (pass --force to overwrite)"
        )
    content, meta = build_profile_toml(
        repo,
        checkout_path=resolved_checkout,
        remote_url=remote_url,
        state_dir=resolved_state,
        api_port=api_port,
        backend=backend,
        rex_session=rex_session,
        harness=harness,
        allowed_paths=allowed_paths,
    )
    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_output.write_text(content, encoding="utf-8")
    tokens_path = _write_tokens_file(
        resolved_output.parent / "tokens.env",
        str(meta["worker_token_env"]),
        force=force,
    )

    df_bin = str((Path(sys.executable).parent / "dark-factory").resolve())
    if not Path(df_bin).exists():
        df_bin = shutil.which("dark-factory") or "dark-factory"
    mcp_config = {
        "mcpServers": {
            f"dark-factory-{repo_name}": {
                "command": df_bin,
                "args": [
                    "--config",
                    str(resolved_output),
                    "mcp",
                    "--actor",
                    "contributor:restful-orchestrator",
                ],
            }
        }
    }
    return {
        **meta,
        "profile_path": str(resolved_output),
        "tokens_file": str(tokens_path),
        "checkout_path": str(resolved_checkout) if resolved_checkout else None,
        "state_dir": str(resolved_state),
        "mcp_server_config": mcp_config,
    }
