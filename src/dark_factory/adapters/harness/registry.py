"""Explicit harness catalogue; adding a CLI does not change worker execution."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass

from dark_factory.adapters.harness.antigravity import AntigravityHarness
from dark_factory.adapters.harness.claude_code import ClaudeCodeHarness
from dark_factory.adapters.harness.codex import CodexHarness
from dark_factory.adapters.harness.fake import FakeHarness
from dark_factory.adapters.harness.pi import PiHarness, resolve_credential
from dark_factory.runner import CommandRunner
from dark_factory.secrets import secret


def explicit_credential(route, binary=None):
    return secret(route.get("auth_env", ""))


@dataclass(frozen=True)
class HarnessAdapter:
    name: str
    factory: type
    binary_key: str = ""
    binary_default: str = ""
    roles: frozenset[str] = frozenset({"planner", "critic", "coder", "reviewer"})
    credential_resolver: Callable[[dict, str], str] = explicit_credential
    supports_effort: bool = False
    session_paths: tuple[str, ...] = ()
    credential_files: tuple[str, ...] = ()
    immutable_runtime_files: tuple[str, ...] = ()
    environment_keys: tuple[str, ...] = ()

    def binary(self, cfg):
        return cfg.execution.get(self.binary_key, self.binary_default)

    def available(self, cfg):
        return not self.binary_key or self.factory.available(self.binary(cfg))

    def open(self, cfg, route, prefix=None, env=None):
        if not self.binary_key:
            return self.factory()
        binary = self.binary(cfg)
        code, out, err = CommandRunner(cfg.source_path.parent).supervise(
            [*(prefix or []), binary, "--version"],
            b"",
            10,
            cfg.source_path.parent,
            env or dict(os.environ),
        )
        if code or out.decode().strip() != route["harness_version"]:
            stdout_tail = out.decode("utf-8", errors="replace")[-300:]
            stderr_tail = err.decode("utf-8", errors="replace")[-300:]
            raise RuntimeError(
                f"{self.name} version differs from pinned route: exit code {code}; "
                f"stdout={stdout_tail!r}; stderr={stderr_tail!r}"
            )
        return self.factory(binary)

    def scrub_credentials(self, runtime):
        from dark_factory.adapters.harness.credential_file import scrub_file

        return sum(scrub_file(runtime, path) for path in self.credential_files)


ADAPTERS = {
    adapter.name: adapter
    for adapter in (
        HarnessAdapter("fake", FakeHarness),
        HarnessAdapter(
            "pi",
            PiHarness,
            "pi_binary",
            "pi",
            credential_resolver=resolve_credential,
            session_paths=("agent/sessions",),
            immutable_runtime_files=("agent/models.json", "agent/settings.json"),
            environment_keys=("PI_CODING_AGENT_DIR", "PI_OFFLINE", "PI_TELEMETRY"),
        ),
        HarnessAdapter(
            "agy",
            AntigravityHarness,
            "agy_binary",
            "agy",
            supports_effort=True,
            immutable_runtime_files=("home/.gemini/antigravity-cli/settings.json",),
            environment_keys=("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL", "NO_COLOR"),
        ),
        HarnessAdapter(
            "codex",
            CodexHarness,
            "codex_binary",
            "codex",
            supports_effort=True,
            session_paths=("codex-agent/sessions",),
            credential_files=("codex-agent/auth.json",),
            environment_keys=("CODEX_HOME",),
        ),
        HarnessAdapter(
            "claude-code",
            ClaudeCodeHarness,
            "claude_binary",
            "claude",
            frozenset({"planner", "critic", "reviewer"}),
            supports_effort=True,
            environment_keys=(
                "CLAUDE_CODE_OAUTH_TOKEN",
                "CLAUDE_CODE_TMPDIR",
                "CLAUDE_CODE_SAFE_MODE",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
                "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL",
                "ENABLE_CLAUDEAI_MCP_SERVERS",
                "DISABLE_UPDATES",
                "DISABLE_EXTRA_USAGE_COMMAND",
                "DISABLE_COMPACT",
                "CLAUDE_CODE_MAX_RETRIES",
                "FALLBACK_FOR_ALL_PRIMARY_MODELS",
            ),
        ),
    )
}


def adapter_for(name):
    try:
        return ADAPTERS[name]
    except KeyError:
        raise RuntimeError("unsupported harness; no fallback permitted") from None


def capabilities(cfg):
    return [
        "native",
        *(
            "environment:" + name
            for name, recipe in cfg.environments.items()
            if recipe["kind"] in {"native", "macos-sandbox"}
        ),
        *(name for name, adapter in ADAPTERS.items() if adapter.available(cfg)),
        # What this machine offers to stages that ask for it (toolchains, devices).
        *("label:" + label for label in cfg.runners["local"]["labels"]),
    ]


def credential_for(route, cfg=None):
    adapter = adapter_for(route.get("harness", "pi"))
    binary = adapter.binary(cfg) if cfg else adapter.binary_default
    return adapter.credential_resolver(route, binary)
