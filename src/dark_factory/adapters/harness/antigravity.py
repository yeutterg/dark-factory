"""Google Antigravity CLI assignments through an explicit Gemini API route."""

from __future__ import annotations

import json
import math
import re
import shutil
from decimal import Decimal
from pathlib import Path

from dark_factory.adapters.harness.base import HarnessEvent, HarnessResult
from dark_factory.adapters.harness.streaming import JsonLines, StreamingCliHarness
from dark_factory.redaction import redact
from dark_factory.runner import CommandRunner

EXECUTABLE_CUSTOMIZATIONS = (
    ".agents/hooks.json",
    ".agents/mcp_config.json",
    ".agents/plugins",
    ".agents/plugins.json",
)
USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_tokens",
    "total_tokens",
)


def agy_environment(base: dict, credential: str, endpoint: str) -> dict[str, str]:
    """Build a fresh CLI environment without inheriting another Google route."""
    allowed = {
        "PATH",
        "HOME",
        "LANG",
        "TMPDIR",
        "PYTHONDONTWRITEBYTECODE",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
    }
    return {
        **{key: value for key, value in base.items() if key in allowed},
        "GEMINI_API_KEY": credential,
        "GOOGLE_GEMINI_BASE_URL": endpoint,
        "NO_COLOR": "1",
    }


def validate_agy_route(route: dict) -> None:
    """Require the first-party API path and enough evidence to settle its cost."""
    if (
        route.get("provider") != "google-gemini-api"
        or route.get("endpoint") != "https://generativelanguage.googleapis.com"
        or route.get("api")
    ):
        raise ValueError("AGY requires its native first-party Gemini API route")
    if not route.get("auth_env"):
        raise ValueError("AGY requires an explicit Gemini API credential reference")
    if not re.fullmatch(r"gemini-[a-z0-9][a-z0-9.-]*", route.get("model") or ""):
        raise ValueError("AGY requires an explicit Gemini model slug")
    if route.get("effort", "high") not in {"low", "medium", "high", "xhigh", "max"}:
        raise ValueError("unsupported AGY effort")
    pricing = route.get("pricing", {})
    if pricing and (
        not isinstance(pricing, dict)
        or set(pricing) != {"input", "output", "cache_read", "cache_write"}
        or any(
            type(value) not in {int, float} or not math.isfinite(value) or value < 0
            for value in pricing.values()
        )
    ):
        raise ValueError("AGY pricing needs four finite non-negative rates")
    if route.get("evidence_kind") == "live" and (
        not pricing
        or not route.get("pricing_evidence", "").strip()
        or not (pricing["input"] > 0 or pricing["output"] > 0)
        or pricing["cache_write"] != 0
    ):
        raise ValueError(
            "live AGY routes require pinned positive pricing, pricing_evidence, "
            "and zero cache_write until the CLI reports that counter"
        )


def _settings(runtime: Path) -> Path:
    path = runtime / "home" / ".gemini" / "antigravity-cli" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "modelProvider": "gemini",
                "agentMode": "accept-edits",
                "toolPermission": "always-proceed",
                "allowNonWorkspaceAccess": False,
                "disableSlashCommands": True,
                "enableTerminalSandbox": False,
                "historySize": 0,
                "notifications": False,
                "showTips": False,
                "permissions": {
                    "allow": ["command(*)"],
                    "deny": ["read_url(*)", "execute_url(*)", "mcp(*)"],
                    "ask": [],
                },
            }
        )
    )
    return path


def _reject_executable_customizations(workspace: Path) -> None:
    for relative in EXECUTABLE_CUSTOMIZATIONS:
        if (workspace / relative).exists():
            raise ValueError(
                f"AGY workspace executable customization is not allowed: {relative}"
            )


def _usage(value: object, live: bool) -> dict[str, int]:
    if not isinstance(value, dict) or any(
        type(value.get(field)) is not int or value[field] < 0 for field in USAGE_FIELDS
    ):
        raise ValueError("invalid AGY usage")
    usage = {field: value[field] for field in USAGE_FIELDS}
    if live and usage["total_tokens"] <= 0:
        raise ValueError("live AGY usage is empty")
    return usage


class AntigravityHarness(StreamingCliHarness):
    name = "agy"

    @staticmethod
    def validate_route(route) -> None:
        validate_agy_route(vars(route))

    def __init__(self, binary: str = "agy") -> None:
        super().__init__(shutil.which(binary) or binary)

    def start(self, prompt: str, workspace: Path, extra=None):
        extra = extra or {}
        route = extra["route"]
        validate_agy_route(route)
        if not extra.get("prefix") and route.get("evidence_kind") != "simulation":
            raise ValueError("AGY requires an isolated execution environment")
        workspace = Path(workspace).resolve()
        _reject_executable_customizations(workspace)
        runtime = Path(extra["runtime"])
        settings = _settings(runtime)
        credential = extra["env"].get(route["auth_env"], "")
        if not credential:
            raise ValueError("AGY Gemini API credential is unavailable")
        env = agy_environment(extra["env"], credential, route["endpoint"])
        argv = [
            *extra.get("prefix", []),
            self.binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            route["model"],
            "--effort",
            route.get("effort", "high"),
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--print-timeout",
            f"{extra['timeout_seconds']}s",
        ]
        stdin = (
            json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
        ).encode()
        session_id = None
        initialized = False
        terminal = None
        parse_error = None
        estimated_cost = Decimal(0)
        usage: dict = {
            "billing_method": "gemini-api",
            "reported_cost": False,
            "cost_status": "unknown-reservation-charged",
        }
        self._cancel.clear()

        def run(emit):
            nonlocal session_id, initialized, terminal, parse_error, estimated_cost

            def handle(line):
                nonlocal session_id, initialized, terminal, parse_error, estimated_cost
                if parse_error:
                    return
                try:
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        raise ValueError("AGY event must be an object")
                    if terminal is not None:
                        raise ValueError("AGY output followed its terminal result")
                    kind = item.get("event")
                    body = item.get(kind, {})
                    if kind not in {"init", "step_update", "result"} or not isinstance(
                        body, dict
                    ):
                        raise ValueError("invalid AGY event")
                    sid = item.get("conversation_id") or body.get("conversation_id")
                    if sid and (
                        not isinstance(sid, str) or session_id and sid != session_id
                    ):
                        raise ValueError("AGY conversation identity changed")
                    if sid:
                        session_id = sid
                    if kind == "init":
                        if initialized or not session_id:
                            raise ValueError("invalid AGY initialization")
                        if body.get("model") != route["model"]:
                            raise ValueError("AGY model differs from approved route")
                        if Path(body.get("cwd", "")).resolve() != workspace:
                            raise ValueError(
                                "AGY workspace differs from approved checkout"
                            )
                        initialized = True
                        emit(HarnessEvent("session", data={"session_id": session_id}))
                    elif kind == "result":
                        if not initialized or not session_id:
                            raise ValueError("AGY result arrived before initialization")
                        terminal = body
                        tokens = _usage(
                            body.get("usage"), route.get("evidence_kind") == "live"
                        )
                        usage["tokens"] = tokens
                        pricing = route.get("pricing", {})
                        if pricing:
                            estimated_cost = (
                                Decimal(str(pricing["input"])) * tokens["input_tokens"]
                                + Decimal(str(pricing["output"]))
                                * tokens["output_tokens"]
                                + Decimal(str(pricing["cache_read"]))
                                * tokens["cache_read_tokens"]
                            ) / 1_000_000
                            usage.update(
                                cost=float(estimated_cost),
                                cost_source="approved-per-token-pricing",
                                cost_status="client-estimate-not-provider-bill",
                            )
                            if math.ceil(estimated_cost * 100) > extra["budget_cents"]:
                                raise ValueError("AGY attempt budget reached")
                        if body.get("status") != "SUCCESS":
                            raise ValueError(
                                "AGY did not complete successfully: "
                                + str(body.get("error", body.get("status", "unknown")))[
                                    :1000
                                ]
                            )
                    emit(HarnessEvent(kind, data=item))
                except (ValueError, TypeError, OSError) as exc:
                    parse_error = str(exc)
                    self.cancel()

            lines = JsonLines(handle)
            try:
                code, _, stderr = CommandRunner(
                    workspace,
                    extra["max_output_bytes"],
                    backend=extra.get("subprocess_backend"),
                ).supervise(
                    argv,
                    stdin,
                    extra["timeout_seconds"],
                    workspace,
                    env,
                    should_stop=self._cancel.is_set,
                    on_output=lines,
                    on_start=extra.get("on_start"),
                    on_handle=extra.get("on_handle"),
                    runtime_dir=runtime,
                    label=extra.get("label"),
                    redactions=extra.get("redactions"),
                )
                lines.flush()
                error = parse_error
                if code and not error:
                    detail = redact(
                        stderr.decode(errors="replace")[-2000:].strip(), [credential]
                    )
                    error = f"AGY CLI exited {code}" + (f": {detail}" if detail else "")
                if not initialized or terminal is None:
                    error = error or "incomplete AGY event stream"
                answer = terminal.get("response", "") if terminal else ""
                if not isinstance(answer, str) or not answer.strip():
                    error = error or "AGY returned no final output"
                    answer = ""
                known = bool(route.get("pricing")) and not error
                if not known:
                    usage["partial_estimate_usd"] = float(estimated_cost)
                    usage["cost_status"] = "unknown-reservation-charged"
                self._result = HarnessResult(
                    not error,
                    answer,
                    usage,
                    session_id,
                    cost_cents=(
                        math.ceil(estimated_cost * 100)
                        if known
                        else max(extra["budget_cents"], math.ceil(estimated_cost * 100))
                    ),
                    error=error,
                )
            except Exception as exc:
                usage["partial_estimate_usd"] = float(estimated_cost)
                usage["cost_status"] = "unknown-reservation-charged"
                self._result = HarnessResult(
                    False,
                    "",
                    usage,
                    session_id,
                    cost_cents=max(
                        extra["budget_cents"], math.ceil(estimated_cost * 100)
                    ),
                    error=parse_error or redact(str(exc), [credential]),
                )
            finally:
                # The file is an approved runtime input, not durable user state.
                settings.unlink(missing_ok=True)

        yield from self._stream(run)
