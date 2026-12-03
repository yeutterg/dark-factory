"""Machine-level setup and per-repository profile wizard with strong defaults."""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dark_factory.adapters.env import linux_bwrap
from dark_factory.adapters.git.github import (
    CODE_HOST_CLI_TOOL,
    default_remote_url,
    detect_cli_login,
)

TOOL_NAMES = (CODE_HOST_CLI_TOOL, "codex", "claude-code", "agy", "pi")
ROLES = ("planner", "critic", "coder", "reviewer")

_HARNESS_ALIASES = {"claude": "claude-code"}

_HARNESS_DEFAULTS: dict[str, dict[str, Any]] = {
    "codex": {
        "binary": "codex",
        "model": "gpt-5.6-sol",
        "account_kind": "subscription",
        "provider": "chatgpt-subscription",
        "endpoint": "https://chatgpt.com/backend-api",
        "auth_env": "CODEX_AUTH_JSON",
        "version_fallback": "codex-cli 0.1.0",
        "self_sandbox": True,
        "read_only": False,
    },
    "claude-code": {
        "binary": "claude",
        "model": "claude-opus-5-5",
        "account_kind": "subscription",
        "provider": "claude-subscription",
        "endpoint": "https://api.anthropic.com",
        "auth_env": "CLAUDE_OAUTH_TOKEN",
        "version_fallback": "claude-code 2.0.0",
        "self_sandbox": False,
        "read_only": True,
    },
    "agy": {
        "binary": "agy",
        "model": "gemini-4-neon",
        "role_models": {
            "planner": "gemini-4-neon",
            "critic": "gemini-4-neon",
            "coder": "gemini-4-hydrogen",
            "reviewer": "gemini-4-neon",
        },
        "account_kind": "api",
        "provider": "google-gemini-api",
        "endpoint": "https://generativelanguage.googleapis.com",
        "auth_env": "GEMINI_API_KEY",
        "version_fallback": "agy 1.0.0",
        "self_sandbox": False,
        "read_only": False,
        "pricing": {
            "gemini-4-neon": {
                "input": 2.5,
                "output": 15.0,
                "cache_read": 0.25,
                "cache_write": 0,
            },
            "gemini-4-hydrogen": {
                "input": 0.5,
                "output": 3.0,
                "cache_read": 0.05,
                "cache_write": 0,
            },
        },
        "pricing_evidence": "Operator-configured Gemini API list pricing (USD per 1M tokens); verify current rates before live spend.",
    },
    "pi": {
        "binary": "pi",
        "model": "deepseek/deepseek-4.1-flash",
        "account_kind": "api",
        "provider": "openrouter",
        "endpoint": "https://openrouter.ai/api/v1",
        "auth_env": "OPENROUTER_API_KEY",
        "version_fallback": "pi 1.0.0",
        "self_sandbox": False,
        "read_only": False,
    },
}


def normalize_harness_name(name: str) -> str:
    clean = (name or "").strip()
    return _HARNESS_ALIASES.get(clean, clean)


def _safe_slug(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", repo).strip("._-") or "repo"


def _detect_version(binary: str, fallback: str) -> str:
    for flag in ("--version", "version"):
        try:
            proc = subprocess.run(
                [binary, flag],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode != 0:
                continue
            line = (proc.stdout or proc.stderr or "").strip().splitlines()
            if line and line[0].strip():
                return line[0].strip()[:80]
        except (OSError, subprocess.TimeoutExpired):
            return fallback
    return fallback


def _detect_harness_binary(harness: str) -> str:
    hname = normalize_harness_name(harness)
    binary_name = str(_HARNESS_DEFAULTS[hname]["binary"])
    if hname == "codex":
        bundled = Path("/usr/lib/chatgpt/resources/codex")
        try:
            info = bundled.stat()
            if info.st_uid == 0 and bundled.is_file() and os.access(bundled, os.X_OK):
                return str(bundled)
        except OSError:
            pass
    found = shutil.which(binary_name)
    if found:
        if "mise" in found.lower():
            try:
                proc = subprocess.run(
                    ["mise", "which", binary_name],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                candidate = Path(proc.stdout.strip())
                if (
                    proc.returncode == 0
                    and candidate.is_absolute()
                    and candidate.is_file()
                    and os.access(candidate, os.X_OK)
                ):
                    return str(candidate.resolve())
            except (OSError, subprocess.TimeoutExpired):
                pass
        return str(Path(found).resolve())
    return f"/usr/bin/{binary_name}"


def _detect_default_coder_harness(preferred: str = "") -> str:
    norm = normalize_harness_name(preferred)
    if norm in _HARNESS_DEFAULTS and not _HARNESS_DEFAULTS[norm]["read_only"]:
        return norm
    for name in ("codex", "agy", "pi"):
        if shutil.which(str(_HARNESS_DEFAULTS[name]["binary"])):
            return name
    return "codex"


def _detect_backend(preferred: str = "") -> str:
    if preferred in {"rex", "herdr", "direct"}:
        return preferred
    if shutil.which("rex"):
        return "rex"
    if shutil.which("herdr"):
        return "herdr"
    return "direct"


def _check_codex_auth_file(path: Path) -> tuple[bool, str]:
    """Verify ~/.codex/auth.json has ChatGPT subscription tokens without exposing values."""
    if not path.is_file():
        return False, "auth.json missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tokens = data.get("tokens") if isinstance(data, dict) else None
        if (
            isinstance(data, dict)
            and data.get("auth_mode") == "chatgpt"
            and not data.get("OPENAI_API_KEY")
            and isinstance(tokens, dict)
            and all(
                isinstance(tokens.get(k), str) and bool(tokens.get(k))
                for k in ("access_token", "refresh_token", "id_token")
            )
        ):
            return True, "chatgpt subscription auth.json"
        return False, "auth.json present but not ChatGPT subscription auth"
    except (OSError, json.JSONDecodeError, TypeError):
        return False, "auth.json unreadable"


def _check_claude_creds_file(path: Path) -> tuple[bool, str]:
    """Verify ~/.claude/.credentials.json has a Claude OAuth token without exposing it."""
    if not path.is_file():
        return False, "credentials.json missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
        token = oauth.get("accessToken") if isinstance(oauth, dict) else None
        if not isinstance(token, str) or not token.startswith("sk-ant-oat01-"):
            return False, "credentials.json present without valid OAuth token"
        expires_at = oauth.get("expiresAt") if isinstance(oauth, dict) else None
        if isinstance(expires_at, (int, float)) and expires_at > 0:
            # expiresAt is epoch milliseconds in Claude Code credentials.
            exp_sec = expires_at / 1000.0 if expires_at > 1e12 else float(expires_at)
            if exp_sec < time.time():
                return False, "claude OAuth token expired (run `claude` to refresh)"
        return True, "claude.ai subscription OAuth token"
    except (OSError, json.JSONDecodeError, TypeError):
        return False, "credentials.json unreadable"


def _detect_runtime_tools() -> dict[str, dict[str, str]]:
    """Detect supporting host runtime binaries (rex, herdr, bwrap, git)."""
    out: dict[str, dict[str, str]] = {}
    for binary in ("rex", "herdr", "bwrap", "git"):
        found = shutil.which(binary)
        out[binary] = {
            "installed": "true" if found else "false",
            "path": str(Path(found).resolve()) if found else "",
            "version": _detect_version(binary, "") if found else "",
        }
    return out


def _detect_host_login_bindings(home: Path | None = None) -> dict[str, dict[str, str]]:
    """Detect installed tools and live login status on this machine (no secrets exposed)."""
    root = (home or Path.home()).expanduser().resolve()
    codex_auth = root / ".codex" / "auth.json"
    claude_creds = root / ".claude" / ".credentials.json"
    codex_bin = shutil.which("codex")
    codex_ok, codex_detail = _check_codex_auth_file(codex_auth)
    claude_bin = shutil.which("claude")
    claude_ok, claude_detail = _check_claude_creds_file(claude_creds)
    agy_bin = shutil.which("agy")
    agy_ok = bool(os.environ.get("GEMINI_API_KEY"))
    pi_bin = shutil.which("pi")
    pi_env = (
        "OPENROUTER_API_KEY"
        if os.environ.get("OPENROUTER_API_KEY")
        else (
            "OPENAI_API_KEY"
            if os.environ.get("OPENAI_API_KEY")
            else "OPENROUTER_API_KEY"
        )
    )
    pi_ok = bool(os.environ.get(pi_env))
    gh_info = detect_cli_login()
    return {
        CODE_HOST_CLI_TOOL: {
            **gh_info,
            "version": _detect_version(CODE_HOST_CLI_TOOL, "")
            if gh_info.get("installed") == "true"
            else "",
        },
        "codex": {
            "kind": "file",
            "file": str(codex_auth),
            "installed": "true" if codex_bin else "false",
            "logged_in": "true" if codex_ok else "false",
            "detected": "true" if (codex_bin and codex_ok) else "false",
            "version": _detect_version("codex", "") if codex_bin else "",
            "detail": codex_detail if codex_bin else f"not installed ({codex_detail})",
        },
        "claude-code": {
            "kind": "json_file",
            "file": str(claude_creds),
            "json_path": "claudeAiOauth.accessToken",
            "installed": "true" if claude_bin else "false",
            "logged_in": "true" if claude_ok else "false",
            "detected": "true" if (claude_bin and claude_ok) else "false",
            "version": _detect_version("claude", "") if claude_bin else "",
            "detail": claude_detail
            if claude_bin
            else f"not installed ({claude_detail})",
        },
        "agy": {
            "kind": "env",
            "env": "GEMINI_API_KEY",
            "installed": "true" if agy_bin else "false",
            "logged_in": "true" if agy_ok else "false",
            "detected": "true" if (agy_bin and agy_ok) else "false",
            "version": _detect_version("agy", "") if agy_bin else "",
            "detail": (
                "GEMINI_API_KEY set"
                if agy_ok
                else ("installed, GEMINI_API_KEY unset" if agy_bin else "not installed")
            ),
        },
        "pi": {
            "kind": "env",
            "env": pi_env,
            "installed": "true" if pi_bin else "false",
            "logged_in": "true" if pi_ok else "false",
            "detected": "true" if (pi_bin and pi_ok) else "false",
            "version": _detect_version("pi", "") if pi_bin else "",
            "detail": (
                f"{pi_env} set"
                if pi_ok
                else (f"installed, {pi_env} unset" if pi_bin else "not installed")
            ),
        },
    }


def default_machine_path() -> Path:
    return (Path.home() / ".config" / "dark-factory" / "machine.toml").resolve()


def load_machine_config(path: Path | None = None) -> dict[str, Any]:
    """Load machine.toml if present; otherwise return live auto-detected defaults."""
    target = Path(path).expanduser().resolve() if path else default_machine_path()
    detected = _detect_host_login_bindings()
    defaults: dict[str, Any] = {
        "schema_version": 1,
        "subprocess": {
            "backend": _detect_backend(),
            "rex_session": "Dark Factory",
            "rex_binary": shutil.which("rex") or "rex",
            "herdr_binary": shutil.which("herdr") or "herdr",
        },
        "logins": {tool: {"mode": "inherit", **detected[tool]} for tool in TOOL_NAMES},
    }
    if not target.is_file():
        return defaults
    raw = tomllib.loads(target.read_text(encoding="utf-8"))
    if isinstance(raw.get("subprocess"), dict):
        defaults["subprocess"].update(raw["subprocess"])
    if isinstance(raw.get("logins"), dict):
        for tool in TOOL_NAMES:
            if isinstance(raw["logins"].get(tool), dict):
                defaults["logins"][tool].update(raw["logins"][tool])
    return defaults


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_list(items: list[str]) -> str:
    return "[" + ", ".join(_toml_str(item) for item in items) + "]"


def init_machine(
    *,
    output_path: Path | None = None,
    backend: str = "",
    rex_session: str = "Dark Factory",
    sandboxed_tools: list[str] | None = None,
    sandbox_overrides: dict[str, str] | None = None,
    interactive: bool = False,
    force: bool = False,
    home: Path | None = None,
) -> dict[str, Any]:
    """Initialize machine-level defaults: inherit host logins unless sandboxed per tool."""
    resolved_output = (
        Path(output_path).expanduser().resolve()
        if output_path
        else default_machine_path()
    )
    if resolved_output.exists() and not force:
        raise FileExistsError(
            f"machine config already exists at {resolved_output} (pass --force to overwrite)"
        )
    chosen_backend = _detect_backend(backend)
    detected = _detect_host_login_bindings(home=home)
    sandboxed = {normalize_harness_name(t) for t in (sandboxed_tools or [])}
    overrides = {
        normalize_harness_name(k): v for k, v in (sandbox_overrides or {}).items()
    }

    if interactive:
        answer = input(
            f"Subprocess backend [rex/herdr/direct] ({chosen_backend}): "
        ).strip()
        if answer in {"rex", "herdr", "direct"}:
            chosen_backend = answer
        if chosen_backend == "rex":
            sess = input(f"Rex session label ({rex_session}): ").strip()
            if sess:
                rex_session = sess
        for tool in TOOL_NAMES:
            default_mode = "sandboxed" if tool in sandboxed else "inherit"
            status = detected[tool]
            badge = (
                "installed + logged in"
                if status.get("installed") == "true"
                and status.get("logged_in") == "true"
                else (
                    "installed, not logged in"
                    if status.get("installed") == "true"
                    else "not installed"
                )
            )
            detail = status.get("detail", "")
            choice = (
                input(
                    f"Login mode for {tool} ({badge}{'; ' + detail if detail else ''}) "
                    f"[inherit/sandboxed] ({default_mode}): "
                )
                .strip()
                .lower()
            )
            if choice == "sandboxed":
                sandboxed.add(tool)
                cred_path = input(
                    f"  Optional sandboxed credential file for {tool} (blank for env var): "
                ).strip()
                if cred_path:
                    overrides[tool] = cred_path
            elif choice == "inherit":
                sandboxed.discard(tool)

    lines = [
        "# Machine-level Dark Factory defaults (keep untracked outside repositories).",
        "schema_version = 1",
        "",
        "[subprocess]",
        f"backend = {_toml_str(chosen_backend)}",
        f"rex_session = {_toml_str(rex_session)}",
        f"rex_binary = {_toml_str(shutil.which('rex') or 'rex')}",
        f"herdr_binary = {_toml_str(shutil.which('herdr') or 'herdr')}",
        "",
    ]
    login_summary: dict[str, dict[str, str]] = {}
    for tool in TOOL_NAMES:
        mode = "sandboxed" if tool in sandboxed else "inherit"
        info = dict(detected[tool])
        entry: dict[str, str] = {"mode": mode, "kind": info["kind"]}
        if mode == "inherit":
            if "file" in info:
                entry["file"] = info["file"]
            if "json_path" in info:
                entry["json_path"] = info["json_path"]
            if "env" in info:
                entry["env"] = info["env"]
        elif tool in overrides and overrides[tool]:
            entry["file"] = str(Path(overrides[tool]).expanduser().resolve())
        login_summary[tool] = entry
        lines.append(f"[logins.{_toml_str(tool)}]")
        for k, v in entry.items():
            lines.append(f"{k} = {_toml_str(v)}")
        lines.append("")

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_output.write_text("\n".join(lines), encoding="utf-8")
    detected_tools = {
        tool: {
            "installed": detected[tool].get("installed", "false") == "true",
            "logged_in": detected[tool].get("logged_in", "false") == "true",
            "version": detected[tool].get("version", ""),
            "detail": detected[tool].get("detail", ""),
            "mode": login_summary[tool]["mode"],
        }
        for tool in TOOL_NAMES
    }
    return {
        "machine_path": str(resolved_output),
        "backend": chosen_backend,
        "rex_session": rex_session,
        "logins": login_summary,
        "detected_tools": detected_tools,
        "runtime_tools": _detect_runtime_tools(),
    }


def _env_lines_for_login(
    auth_env: str, harness: str, login_cfg: dict[str, str]
) -> list[str]:
    """Render non-secret pointer lines in tokens.env for inherited host logins."""
    if login_cfg.get("mode", "inherit") != "inherit":
        file_override = login_cfg.get("file", "")
        if file_override:
            return [f"{auth_env}_FILE={file_override}"]
        return [f"# Sandboxed {harness}: export {auth_env}=... or {auth_env}_FILE=..."]
    kind = login_cfg.get("kind", "")
    if kind == "file" and login_cfg.get("file"):
        return [f"{auth_env}_FILE={login_cfg['file']}"]
    if kind == "json_file" and login_cfg.get("file"):
        out = [f"{auth_env}_FILE={login_cfg['file']}"]
        if login_cfg.get("json_path"):
            out.append(f"{auth_env}_JSON_PATH={login_cfg['json_path']}")
        return out
    if kind == "env" and login_cfg.get("env"):
        return [f"{auth_env}_ENV={login_cfg['env']}"]
    return []


_COMMON_SOURCE_DIRS = (
    "src",
    "tests",
    "test",
    "app",
    "components",
    "packages",
    "lib",
    "crates",
    "contracts",
    "scripts",
    "docs",
    "hooks",
    "utils",
    "data",
    "testing",
    "cmd",
    "pkg",
    "internal",
    "main",
    "openapi",
)


def _detect_allowed_paths(checkout_path: Path, protected: list[str]) -> list[str]:
    """Detect existing top-level source directories in a checkout, excluding protected paths."""
    protected_set = set(protected)
    found = [
        name
        for name in _COMMON_SOURCE_DIRS
        if name not in protected_set and (checkout_path / name).is_dir()
    ]
    return found or ["src", "tests"]


def _detect_checkout_checks(checkout_path: Path) -> dict[str, list[str]]:
    """Auto-detect real build/lint/test commands for Python, Node/TS, Rust, Go, or shell repos."""
    detected: dict[str, list[str]] = {}
    bash = "/usr/bin/bash"

    # Python
    venv_pytest = checkout_path / ".venv" / "bin" / "pytest"
    if venv_pytest.is_file():
        detected["pytest"] = [str(venv_pytest.resolve()), "-q"]
    elif (checkout_path / "pyproject.toml").is_file() or (
        checkout_path / "pytest.ini"
    ).is_file():
        sibling_pytest = Path(sys.executable).parent / "pytest"
        detected["pytest"] = [
            str(sibling_pytest) if sibling_pytest.is_file() else "pytest",
            "-q",
            "-o",
            "cache_dir=/tmp/dark-factory-pytest-cache",
        ]

    # Node / JS / TS
    pkg_json = checkout_path / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
        except (OSError, json.JSONDecodeError):
            scripts = None
        if isinstance(scripts, dict) and scripts:
            if (checkout_path / "yarn.lock").is_file():
                runner = "yarn"
            elif (checkout_path / "pnpm-lock.yaml").is_file():
                runner = "pnpm"
            else:
                runner = "npm run"
            for candidate in ("typecheck", "ts:check", "check-types"):
                if candidate in scripts:
                    detected["typecheck"] = [bash, "-c", f"{runner} {candidate}"]
                    break
            if "lint" in scripts:
                detected["lint"] = [bash, "-c", f"{runner} lint"]
            if "test" in scripts:
                detected["test"] = [bash, "-c", f"{runner} test"]

    # Rust
    if (checkout_path / "Cargo.toml").is_file():
        detected["cargo-fmt"] = [bash, "-c", "cargo fmt --all -- --check"]
        detected["cargo-clippy"] = [
            bash,
            "-c",
            "cargo clippy --workspace --all-targets -- -D warnings",
        ]
        detected["cargo-test"] = [bash, "-c", "cargo test --workspace"]

    # Go
    if (checkout_path / "go.mod").is_file():
        detected["go-test"] = [bash, "-c", "go test ./..."]

    # Repository pre-commit check script
    pre_commit = checkout_path / "scripts" / "test" / "run_pre_commit_checks.sh"
    if pre_commit.is_file():
        detected["pre-commit"] = [bash, "scripts/test/run_pre_commit_checks.sh"]

    return detected


def _detect_host_toolchains(
    checkout_path: Path | None = None, home: Path | None = None
) -> tuple[list[str], list[str], dict[str, str]]:
    """Detect read-only host toolchain directories (Rust, Node/mise, Go) for local-bwrap."""
    root = (home or Path.home()).expanduser().resolve()
    ro_binds: list[str] = []
    extra_path: list[str] = []
    toolchain_env: dict[str, str] = {}

    def _add_ro(p: Path) -> None:
        s = str(p)
        if p.exists() and s not in ro_binds:
            ro_binds.append(s)

    def _add_path(p: Path) -> None:
        s = str(p)
        if p.is_dir() and s not in extra_path:
            extra_path.append(s)

    cargo_dir = root / ".cargo"
    rustup_dir = root / ".rustup"
    if cargo_dir.is_dir():
        _add_ro(cargo_dir)
        toolchain_env["CARGO_HOME"] = str(cargo_dir)
        _add_path(cargo_dir / "bin")
    if rustup_dir.is_dir():
        _add_ro(rustup_dir)
        toolchain_env["RUSTUP_HOME"] = str(rustup_dir)

    mise_dir = root / ".local" / "share" / "mise"
    if mise_dir.is_dir():
        _add_ro(mise_dir)
        toolchain_env["MISE_DATA_DIR"] = str(mise_dir)
        # Prefer direct tool install bins (node, yarn, go, etc.) over shims inside bwrap
        for tool in ("node", "yarn", "pnpm", "go"):
            found = shutil.which(tool)
            if not found:
                continue
            resolved = Path(found).resolve()
            if resolved.is_relative_to(mise_dir):
                _add_path(resolved.parent)
        _add_path(mise_dir / "shims")

    nvm_dir = root / ".nvm"
    if nvm_dir.is_dir():
        _add_ro(nvm_dir)
        toolchain_env["NVM_DIR"] = str(nvm_dir)

    local_bin = root / ".local" / "bin"
    if local_bin.is_dir():
        _add_ro(local_bin)
        _add_path(local_bin)

    if checkout_path is not None:
        nm = (checkout_path / "node_modules").resolve()
        if nm.is_dir():
            _add_ro(nm)
            toolchain_env["NODE_PATH"] = str(nm)
            _add_path(nm / ".bin")

    return ro_binds, extra_path, toolchain_env


def _detect_tiered_role_harnesses(preferred_coder: str = "") -> dict[str, str]:
    """Pair a frontier reasoning harness (plan/critique/review) with a fast coder harness."""
    installed = {
        name
        for name, info in _HARNESS_DEFAULTS.items()
        if shutil.which(str(info["binary"]))
    }
    frontier = next(
        (name for name in ("claude-code", "codex", "agy") if name in installed),
        "claude-code",
    )
    coder_norm = normalize_harness_name(preferred_coder)
    if (
        coder_norm in _HARNESS_DEFAULTS
        and not _HARNESS_DEFAULTS[coder_norm]["read_only"]
    ):
        fast_coder = coder_norm
    else:
        fast_coder = next(
            (name for name in ("agy", "pi", "codex") if name in installed),
            _detect_default_coder_harness(),
        )
    return {
        "planner": frontier,
        "critic": frontier,
        "coder": fast_coder,
        "reviewer": frontier,
    }


def _next_available_port(
    profiles_root: Path, *, exclude: Path | None = None, base: int = 8745
) -> int:
    """Choose the lowest unused loopback API port across sibling profiles."""
    used: set[int] = set()
    excluded = exclude.resolve() if exclude is not None else None
    if profiles_root.is_dir():
        for candidate in profiles_root.glob("*/factory.toml"):
            try:
                if excluded is not None and candidate.resolve() == excluded:
                    continue
                raw = tomllib.loads(candidate.read_text(encoding="utf-8"))
                port = raw.get("runtime", {}).get("api_port")
                if isinstance(port, int) and 1 <= port <= 65535:
                    used.add(port)
            except (OSError, tomllib.TOMLDecodeError):
                continue
    port = base
    while port in used and port < 65535:
        port += 1
    return port


def build_profile_toml(
    repo: str,
    *,
    checkout_path: Path | None = None,
    remote_url: str = "",
    state_dir: Path,
    api_port: int = 8745,
    backend: str = "",
    rex_session: str = "",
    harness: str = "",
    tiered: bool = False,
    role_harnesses: dict[str, str] | None = None,
    role_models: dict[str, str] | None = None,
    allowed_paths: list[str] | None = None,
    check_argv: list[str] | None = None,
    checks: dict[str, list[str]] | None = None,
    machine_config: dict[str, Any] | None = None,
    sandboxed_tools: list[str] | None = None,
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

    machine = machine_config or load_machine_config()
    sub_defaults = machine.get("subprocess", {})
    chosen_backend = _detect_backend(backend or str(sub_defaults.get("backend", "")))
    chosen_rex_session = rex_session or str(
        sub_defaults.get("rex_session") or "Dark Factory"
    )
    rex_bin = str(sub_defaults.get("rex_binary") or shutil.which("rex") or "rex")
    herdr_bin = str(
        sub_defaults.get("herdr_binary") or shutil.which("herdr") or "herdr"
    )

    slug = _safe_slug(repo)
    project_id = re.sub(r"[^a-z0-9-]+", "-", repo.lower()).strip("-")[:48] or "factory"
    project_prefix = project_id.upper().replace("-", "_")
    worker_token_env = f"{project_prefix}_WORKER_TOKEN"

    default_coder = _detect_default_coder_harness(harness)
    tiered_defaults = _detect_tiered_role_harnesses(harness) if tiered else {}
    resolved_roles: dict[str, str] = {}
    for role in ROLES:
        override = (role_harnesses or {}).get(role, "")
        norm = (
            normalize_harness_name(override)
            if override
            else tiered_defaults.get(role, default_coder)
        )
        if norm not in _HARNESS_DEFAULTS:
            raise ValueError(f"unsupported harness for {role}: {norm!r}")
        if role == "coder" and _HARNESS_DEFAULTS[norm]["read_only"]:
            raise ValueError(f"harness {norm!r} is read-only and cannot be coder")
        resolved_roles[role] = norm

    used_harnesses = sorted(set(resolved_roles.values()))
    harness_bins: dict[str, str] = {}
    harness_versions: dict[str, str] = {}
    auth_envs: dict[str, str] = {}
    self_sandbox_bins: list[str] = []
    for hname in used_harnesses:
        hinfo = _HARNESS_DEFAULTS[hname]
        hbin = _detect_harness_binary(hname)
        harness_bins[hname] = hbin
        harness_versions[hname] = _detect_version(hbin, str(hinfo["version_fallback"]))
        auth_envs[hname] = f"{project_prefix}_{hinfo['auth_env']}"
        if hinfo["self_sandbox"] and hbin not in self_sandbox_bins:
            self_sandbox_bins.append(hbin)

    driver_path = Path(linux_bwrap.__file__).resolve()
    driver_sha = hashlib.sha256(driver_path.read_bytes()).hexdigest()
    ro_binds, extra_path, toolchain_env = _detect_host_toolchains(
        checkout_path=checkout_path
    )
    protected = ["factory", ".github", ".factory-skill"]
    if checkout_path is not None:
        protected.extend(
            name
            for name in (
                "pyproject.toml",
                "pytest.ini",
                "conftest.py",
                "package.json",
                "Cargo.toml",
                "Makefile",
            )
            if (checkout_path / name).is_file()
        )
    writable = (
        allowed_paths
        if allowed_paths
        else (
            _detect_allowed_paths(checkout_path, protected)
            if checkout_path is not None
            else ["src", "tests"]
        )
    )
    check_commands: dict[str, list[str]] = {}
    if checks:
        for cname, cargv in checks.items():
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", cname) or cname in {
                "tracking",
                "code_host",
            }:
                raise ValueError(f"invalid check command name: {cname!r}")
            if not cargv or not all(isinstance(part, str) and part for part in cargv):
                raise ValueError(f"check command {cname!r} needs a non-empty argv")
            check_commands[cname] = list(cargv)
    if check_argv:
        check_commands["repo-check"] = list(check_argv)
    elif not check_commands:
        detected_checks = (
            _detect_checkout_checks(checkout_path) if checkout_path is not None else {}
        )
        if detected_checks:
            check_commands.update(detected_checks)
        else:
            sibling_pytest = Path(sys.executable).parent / "pytest"
            check_commands["repo-check"] = [
                str(sibling_pytest) if sibling_pytest.is_file() else "pytest",
                "-q",
                "-o",
                "cache_dir=/tmp/dark-factory-pytest-cache",
            ]

    sandboxed_set = {normalize_harness_name(t) for t in (sandboxed_tools or [])}
    logins: dict[str, dict[str, str]] = {}
    for tool in TOOL_NAMES:
        base_login = dict(
            (machine.get("logins") or {}).get(tool) or {"mode": "inherit"}
        )
        if tool in sandboxed_set:
            base_login["mode"] = "sandboxed"
        logins[tool] = base_login

    harness_bin_table = ", ".join(
        f"{_toml_str(hname)} = {_toml_str(hbin)}"
        for hname, hbin in harness_bins.items()
    )

    lines = [
        f"# Isolated Dark Factory profile for {repo} (keep untracked outside the repo).",
        "schema_version = 1",
        f"repositories = [{_toml_str(repo)}]",
        'skills = ["@archive-before-delete", "@redesign", "@simplify-diff"]',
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
        "[operators]",
        f"humans = {_toml_list([getpass.getuser()])}",
        "",
        "[geography_policy]",
        'blocked_regions = ["CN", "CHINA", "PRC"]',
        "",
        "[budgets]",
        "root_cents = 2500",
        "planning_cents = 900",
        "account_cents = 10000",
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
        "max_plan_revisions = 2",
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
        f"session = {_toml_str(chosen_rex_session)}",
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
        f"protected_paths = {_toml_list(protected)}",
        f"checks = {_toml_list(list(check_commands))}",
        "require_live_evidence = true",
        "",
        "[environments.local-bwrap]",
        'kind = "command"',
        'qualification = "local-bwrap-v1"',
        f"argv = {_toml_list([sys.executable, '-m', 'dark_factory.adapters.env.linux_bwrap'])}",
        'region = "US"',
        'geography_evidence = "Local Linux workstation in US."',
        "cpu = 4",
        "memory_mb = 12288",
        "pids = 512",
        f"harness_binaries = {{ {harness_bin_table} }}",
        f"self_sandbox_binaries = {_toml_list(self_sandbox_bins)}",
        f"driver_files = {{ {_toml_str(str(driver_path))} = {_toml_str(driver_sha)} }}",
    ]
    if ro_binds:
        lines.append(f"ro_binds = {_toml_list(ro_binds)}")
    if extra_path:
        lines.append(f"extra_path = {_toml_list(extra_path)}")
    if toolchain_env:
        tc_table = ", ".join(
            f"{_toml_str(k)} = {_toml_str(v)}" for k, v in sorted(toolchain_env.items())
        )
        lines.append(f"toolchain_env = {{ {tc_table} }}")
    lines.extend(
        [
            "",
            "[workers.local-worker]",
            f"token_env = {_toml_str(worker_token_env)}",
            'environments = ["local-bwrap"]',
            "lease_seconds = 300",
            "max_load = 4.0",
            "",
            "[role_routes]",
        ]
    )
    for role in ROLES:
        lines.append(f"{role} = {_toml_str(f'{resolved_roles[role]}-{role}')}")
    lines.append("")

    for role in ROLES:
        hname = resolved_roles[role]
        hinfo = _HARNESS_DEFAULTS[hname]
        role_defaults = hinfo.get("role_models") or {}
        model = (role_models or {}).get(role) or str(
            role_defaults.get(role) or hinfo["model"]
        )
        route_lines = [
            f"[routes.{hname}-{role}]",
            f"project_id = {_toml_str(project_id)}",
            f"account_kind = {_toml_str(str(hinfo['account_kind']))}",
            'environment = "local-bwrap"',
            f"model = {_toml_str(model)}",
            f"harness = {_toml_str(hname)}",
            f"harness_version = {_toml_str(harness_versions[hname])}",
            f"provider = {_toml_str(str(hinfo['provider']))}",
            f"endpoint = {_toml_str(str(hinfo['endpoint']))}",
            f"billing_account = {_toml_str(f'{slug}-{hname}')}",
            'region = "US"',
            'geography_evidence = "Operator-configured US workstation route."',
            f"auth_env = {_toml_str(auth_envs[hname])}",
            'evidence_kind = "live"',
            f"role = {_toml_str(role)}",
            "max_cents = 300",
        ]
        if hname in {"agy", "claude-code", "codex"}:
            route_lines.append('effort = "low"')
        pricing_map = hinfo.get("pricing")
        if isinstance(pricing_map, dict) and pricing_map:
            rates = pricing_map.get(model) or next(iter(pricing_map.values()))
            route_lines.append(
                "pricing = { "
                + ", ".join(
                    f"{k} = {rates[k]}"
                    for k in ("input", "output", "cache_read", "cache_write")
                )
                + " }"
            )
            route_lines.append(
                f"pricing_evidence = {_toml_str(str(hinfo.get('pricing_evidence') or ''))}"
            )
        route_lines.append("")
        lines.extend(route_lines)

    lines.extend(
        [
            "[commands.tracking]",
            f"argv = {_toml_list([sys.executable, '-m', 'dark_factory', 'adapter', 'github-tracking'])}",
            "timeout_seconds = 30",
            "",
            "[commands.code_host]",
            f"argv = {_toml_list([sys.executable, '-m', 'dark_factory', 'adapter', 'github-codehost'])}",
            "timeout_seconds = 30",
            "",
        ]
    )
    for cname, cargv in check_commands.items():
        lines.extend(
            [
                f"[commands.{_toml_str(cname) if '.' in cname else cname}]",
                f"argv = {_toml_list(cargv)}",
                "timeout_seconds = 300",
                "",
            ]
        )

    meta = {
        "repo": repo,
        "slug": slug,
        "project_id": project_id,
        "source_mode": "local" if checkout_path is not None else "remote",
        "remote": resolved_remote,
        "backend": chosen_backend,
        "rex_session": chosen_rex_session,
        "harness": resolved_roles["coder"],
        "role_harnesses": resolved_roles,
        "harness_binaries": harness_bins,
        "auth_envs": auth_envs,
        "auth_env": auth_envs[resolved_roles["coder"]],
        "worker_token_env": worker_token_env,
        "logins": {h: logins[h] for h in used_harnesses},
        "gh_login_mode": logins[CODE_HOST_CLI_TOOL].get("mode", "inherit"),
        "api_port": int(api_port),
        "checks": list(check_commands),
        "allowed_paths": list(writable),
    }
    return "\n".join(lines), meta


def _write_tokens_file(
    tokens_path: Path,
    worker_token_env: str,
    auth_envs: dict[str, str],
    logins: dict[str, dict[str, str]],
    *,
    force: bool,
) -> Path:
    """Create a mode-0600 local tokens + inherited host-login pointer file."""
    if tokens_path.exists() and not force:
        return tokens_path
    tokens_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Auto-generated local Dark Factory handshake tokens & login pointers (never commit).",
        f"DF_OPERATOR_TOKEN={secrets.token_hex(24)}",
        f"DF_CONTRIBUTOR_TOKEN={secrets.token_hex(24)}",
        f"{worker_token_env}={secrets.token_hex(24)}",
    ]
    for hname, env_name in sorted(auth_envs.items()):
        lines.extend(_env_lines_for_login(env_name, hname, logins.get(hname, {})))
    fd = os.open(tokens_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")
    os.chmod(tokens_path, 0o600)
    return tokens_path


def _worker_profile_toml(meta: dict[str, Any], state_dir: Path) -> str:
    """Render the small outbound-worker profile without another TOML dependency."""
    url = f"http://127.0.0.1:{meta['api_port']}"
    lines = [
        f"url = {_toml_str(url)}",
        f"project_id = {_toml_str(meta['project_id'])}",
        'worker_id = "local-worker"',
        f"token_env = {_toml_str(meta['worker_token_env'])}",
        f"state_dir = {_toml_str(str(state_dir))}",
        "",
    ]
    for hname in sorted(meta["auth_envs"]):
        hinfo = _HARNESS_DEFAULTS[hname]
        account = f"{meta['slug']}-{hname}"
        lines.extend(
            [
                f"[accounts.{_toml_str(account)}]",
                f"provider = {_toml_str(hinfo['provider'])}",
                f"account_kind = {_toml_str(hinfo['account_kind'])}",
                f"auth_env = {_toml_str(meta['auth_envs'][hname])}",
                "",
            ]
        )
    return "\n".join(lines)


def init_worker(
    worker_id: str,
    *,
    url: str,
    config_path: Path,
    output_path: Path | None = None,
    state_dir: Path | None = None,
    environments: list[str] | None = None,
    max_load: float = 4.0,
    soft_load: float | None = None,
    min_free_gb: float = 2,
    max_parallel: int = 1,
    force: bool = False,
) -> dict[str, Any]:
    """Create a standalone, outbound-only worker profile and its token file."""
    from dark_factory.execution.policy import effective_soft_load

    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", worker_id or ""):
        raise ValueError("worker_id must be a lowercase slug")
    parsed = urlparse(url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (
            parsed.scheme == "http"
            and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        )
    ):
        raise ValueError("remote workers require HTTPS or an explicit loopback URL")
    config_path = Path(config_path).expanduser().resolve()
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    project_id = raw.get("project", {}).get("id")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError("factory.toml has no project id")
    envs = environments or ["local"]
    if not all(isinstance(item, str) and item for item in envs):
        raise ValueError("environments must be non-empty names")
    settings = {"max_load": max_load}
    if soft_load is not None:
        settings["soft_load"] = soft_load
    effective = effective_soft_load(settings)
    if max_load <= 0 or effective <= 0 or effective > max_load:
        raise ValueError("soft_load must be positive and no greater than max_load")
    if min_free_gb < 0 or type(max_parallel) is not int or not 1 <= max_parallel <= 32:
        raise ValueError("invalid worker capacity limits")
    output = (
        Path(output_path).expanduser().resolve()
        if output_path
        else config_path.with_name(f"{worker_id}.toml")
    )
    tokens = output.with_name("tokens.env")
    if not force and (output.exists() or tokens.exists()):
        raise FileExistsError("worker profile or tokens.env already exists")
    resolved_state = (
        Path(state_dir).expanduser().resolve()
        if state_dir
        else (Path.home() / ".dark-factory" / worker_id).resolve()
    )
    token_env = re.sub(r"[^A-Z0-9]", "_", f"{project_id}_{worker_id}_TOKEN".upper())
    lines = [
        f"url = {_toml_str(url.rstrip('/'))}",
        f"project_id = {_toml_str(project_id)}",
        f"worker_id = {_toml_str(worker_id)}",
        f"token_env = {_toml_str(token_env)}",
        f"state_dir = {_toml_str(str(resolved_state))}",
        f"environments = {_toml_list(envs)}",
        f"max_load = {float(max_load)}",
        f"soft_load = {effective}",
        f"min_free_gb = {float(min_free_gb)}",
        f"max_parallel = {max_parallel}",
        "",
    ]
    seen_accounts = set()
    for route in raw.get("routes", {}).values():
        account = route.get("billing_account")
        if not account or account in seen_accounts:
            continue
        seen_accounts.add(account)
        lines.extend(
            [
                f"[accounts.{_toml_str(account)}]",
                f"provider = {_toml_str(str(route.get('provider', '')))}",
                f"account_kind = {_toml_str(str(route.get('account_kind', '')))}",
                f"auth_env = {_toml_str(str(route.get('auth_env', '')))}",
                "",
            ]
        )
    snippet = "\n".join(
        [
            f"[workers.{worker_id}]",
            f"token_env = {_toml_str(token_env)}",
            f"max_load = {float(max_load)}",
            f"soft_load = {effective}",
            f"min_free_gb = {float(min_free_gb)}",
            f"max_parallel = {max_parallel}",
            f"environments = {_toml_list(envs)}",
        ]
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(output, 0o644)
    fd = os.open(tokens, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        fp.write(f"{token_env}={secrets.token_hex(32)}\n")
    os.chmod(tokens, 0o600)
    return {
        "worker_profile_path": str(output),
        "tokens_path": str(tokens),
        "worker_id": worker_id,
        "token_env": token_env,
        "controller_toml_snippet": snippet,
    }


def init_profile(
    repo: str,
    *,
    checkout_path: Path | None = None,
    remote_url: str = "",
    output_path: Path | None = None,
    state_dir: Path | None = None,
    machine_path: Path | None = None,
    api_port: int | None = None,
    backend: str = "",
    rex_session: str = "",
    harness: str = "",
    tiered: bool = False,
    role_harnesses: dict[str, str] | None = None,
    role_models: dict[str, str] | None = None,
    allowed_paths: list[str] | None = None,
    check_argv: list[str] | None = None,
    checks: dict[str, list[str]] | None = None,
    sandboxed_tools: list[str] | None = None,
    interactive: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Write an isolated factory.toml + mode-0600 tokens.env using machine defaults."""
    machine = load_machine_config(machine_path)
    role_h = dict(role_harnesses or {})
    role_m = dict(role_models or {})
    sandboxed = list(sandboxed_tools or [])

    if interactive:
        sub = machine.get("subprocess", {})
        cur_backend = backend or str(sub.get("backend") or "rex")
        ans = input(f"Subprocess backend [rex/herdr/direct] ({cur_backend}): ").strip()
        if ans in {"rex", "herdr", "direct"}:
            backend = ans
        if (backend or cur_backend) == "rex":
            cur_sess = rex_session or str(sub.get("rex_session") or "Dark Factory")
            sess = input(f"Rex session label ({cur_sess}): ").strip()
            if sess:
                rex_session = sess
        coder_default = _detect_default_coder_harness(harness)
        coder_h = input(
            f"Coder harness [codex/agy/pi] ({role_h.get('coder', coder_default)}): "
        ).strip()
        if coder_h:
            role_h["coder"] = coder_h
        coder_m = input(
            f"Coder model ({role_m.get('coder', _HARNESS_DEFAULTS[normalize_harness_name(role_h.get('coder', coder_default))]['model'])}): "
        ).strip()
        if coder_m:
            role_m["coder"] = coder_m
        rev_h = input(
            f"Reviewer harness [claude-code/codex/agy/pi] ({role_h.get('reviewer', role_h.get('coder', coder_default))}): "
        ).strip()
        if rev_h:
            role_h["reviewer"] = rev_h
        sb = input(
            "Tools to sandbox instead of inheriting machine login (comma-separated, blank=inherit all): "
        ).strip()
        if sb:
            sandboxed.extend(part.strip() for part in sb.split(",") if part.strip())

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
    chosen_port = api_port
    if chosen_port is None:
        if resolved_output.exists():
            try:
                existing_port = (
                    tomllib.loads(resolved_output.read_text(encoding="utf-8"))
                    .get("runtime", {})
                    .get("api_port")
                )
                if isinstance(existing_port, int) and 1 <= existing_port <= 65535:
                    chosen_port = existing_port
            except (OSError, tomllib.TOMLDecodeError):
                chosen_port = None
        if chosen_port is None:
            chosen_port = _next_available_port(
                resolved_output.parent.parent, exclude=resolved_output
            )
    content, meta = build_profile_toml(
        repo,
        checkout_path=resolved_checkout,
        remote_url=remote_url,
        state_dir=resolved_state,
        api_port=chosen_port,
        backend=backend,
        rex_session=rex_session,
        harness=harness,
        tiered=tiered,
        role_harnesses=role_h or None,
        role_models=role_m or None,
        allowed_paths=allowed_paths,
        check_argv=check_argv,
        checks=checks,
        machine_config=machine,
        sandboxed_tools=sandboxed or None,
    )
    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    resolved_output.write_text(content, encoding="utf-8")
    worker_profile_path = resolved_output.with_name("worker.toml")
    worker_profile_path.write_text(
        _worker_profile_toml(meta, resolved_state / "worker"), encoding="utf-8"
    )
    tokens_path = _write_tokens_file(
        resolved_output.parent / "tokens.env",
        str(meta["worker_token_env"]),
        meta["auth_envs"],
        meta["logins"],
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
        "worker_profile_path": str(worker_profile_path),
        "tokens_file": str(tokens_path),
        "checkout_path": str(resolved_checkout) if resolved_checkout else None,
        "state_dir": str(resolved_state),
        "mcp_server_config": mcp_config,
    }
