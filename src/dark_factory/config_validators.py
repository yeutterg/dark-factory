"""Focused per-table configuration validators extracted from config.py."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any


def validate_remediation_table(
    raw: dict[str, Any],
    routes: dict[str, Any],
    *,
    error_cls: type[Exception],
    fields_fn: Callable[[dict[str, Any], set[str], str], None],
    require_fn: Callable[[dict[str, Any], str, type], Any],
    integer_fn: Callable[[dict[str, Any], str, int, int], int],
) -> None:
    """Validate the optional [remediation] policy table."""
    remediation = raw.get("remediation", {})
    if not isinstance(remediation, dict):
        raise error_cls("remediation must be a table")
    fields_fn(
        remediation,
        {
            "enabled",
            "max_passes",
            "wait_timeout_seconds",
            "poll_interval_seconds",
            "required_reviewers",
            "default_route",
        },
        "remediation",
    )
    if "enabled" in remediation:
        require_fn(remediation, "enabled", bool)
    if integer_fn(remediation, "max_passes", 2, 0) > 2:
        raise error_cls("remediation.max_passes must be <= 2")
    integer_fn(remediation, "wait_timeout_seconds", 900, 0)
    integer_fn(remediation, "poll_interval_seconds", 30, 1)
    req_reviewers = remediation.get("required_reviewers", [])
    if not isinstance(req_reviewers, list) or not all(
        isinstance(r, str) and r.strip() for r in req_reviewers
    ):
        raise error_cls("remediation.required_reviewers must be a list of names")
    if any(
        not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:\[bot\])?", r
        )
        for r in req_reviewers
    ):
        raise error_cls("remediation.required_reviewers contains an invalid bot name")
    default_remediator = remediation.get("default_route")
    if default_remediator is not None:
        if not isinstance(default_remediator, str) or default_remediator not in routes:
            raise error_cls("remediation.default_route must name a configured route")
        from dark_factory.adapters.harness.registry import adapter_for as _adapter_for

        remediator_route = routes[default_remediator]
        if "coder" not in _adapter_for(remediator_route.harness).roles:
            raise error_cls("remediation.default_route harness must support coding")
        is_sim_fake = (
            remediator_route.harness == "fake"
            and remediator_route.evidence_kind == "simulation"
        )
        if remediator_route.role != "coder" and not is_sim_fake:
            raise error_cls("remediation.default_route must be a coder route")
    if remediation.get("enabled", False) and not req_reviewers:
        raise error_cls(
            "remediation.required_reviewers is required when remediation is enabled"
        )


def validate_subprocess_table(
    execution: dict[str, Any],
    *,
    error_cls: type[Exception],
    fields_fn: Callable[[dict[str, Any], set[str], str], None],
) -> None:
    """Validate the optional [execution.subprocess] table."""
    if "subprocess" not in execution:
        return
    from dark_factory.subprocess_backends.base import BACKEND_NAMES, SCOPE_NAMES

    sub = execution["subprocess"]
    if not isinstance(sub, dict):
        raise error_cls("execution.subprocess must be a table")
    fields_fn(
        sub,
        {"backend", "scope", "keep_open", "herdr", "rex"},
        "execution.subprocess",
    )
    if "backend" in sub:
        if not isinstance(sub["backend"], str) or sub["backend"] not in BACKEND_NAMES:
            raise error_cls(
                "execution.subprocess.backend must be 'direct', 'herdr', or 'rex'"
            )
    if "scope" in sub:
        if not isinstance(sub["scope"], str) or sub["scope"] not in SCOPE_NAMES:
            raise error_cls(
                "execution.subprocess.scope must be 'harnesses' or 'attempts'"
            )
    if "keep_open" in sub and type(sub["keep_open"]) is not bool:
        raise error_cls("execution.subprocess.keep_open must be a boolean")
    if "herdr" in sub:
        herdr_cfg = sub["herdr"]
        if not isinstance(herdr_cfg, dict):
            raise error_cls("execution.subprocess.herdr must be a table")
        fields_fn(
            herdr_cfg,
            {"binary", "session", "workspace", "machine"},
            "execution.subprocess.herdr",
        )
        for key in ("binary", "session", "workspace", "machine"):
            if key in herdr_cfg and not isinstance(herdr_cfg[key], str):
                raise error_cls(f"execution.subprocess.herdr.{key} must be a string")
        if "binary" in herdr_cfg and not herdr_cfg["binary"].strip():
            raise error_cls("execution.subprocess.herdr.binary must be non-empty")
    if "rex" in sub:
        rex_cfg = sub["rex"]
        if not isinstance(rex_cfg, dict):
            raise error_cls("execution.subprocess.rex must be a table")
        fields_fn(
            rex_cfg,
            {"binary", "session", "server", "window", "autostart"},
            "execution.subprocess.rex",
        )
        for key in ("binary", "session", "server", "window"):
            if key in rex_cfg and not isinstance(rex_cfg[key], str):
                raise error_cls(f"execution.subprocess.rex.{key} must be a string")
        if "binary" in rex_cfg and not rex_cfg["binary"].strip():
            raise error_cls("execution.subprocess.rex.binary must be non-empty")
        if "autostart" in rex_cfg and type(rex_cfg["autostart"]) is not bool:
            raise error_cls("execution.subprocess.rex.autostart must be a boolean")


def validate_completion_review_table(
    raw: dict[str, Any],
    blocked_regions: set[str],
    *,
    error_cls: type[Exception],
    fields_fn: Callable[[dict[str, Any], set[str], str], None],
    integer_fn: Callable[[dict[str, Any], str, int, int], int],
) -> None:
    """Validate the optional [completion_review] policy table."""
    import math

    table = raw.get("completion_review", {})
    if not isinstance(table, dict):
        raise error_cls("completion_review must be a table")
    if not table:
        return
    fields_fn(
        table,
        {
            "enabled",
            "model",
            "endpoint",
            "auth_env",
            "provider",
            "region",
            "input_price",
            "output_price",
            "pricing_evidence",
            "budget_cents",
            "max_continuations",
            "max_plan_chars",
            "max_diff_chars",
            "max_output_chars",
            "max_output_tokens",
            "min_confidence",
            "status_poll_seconds",
        },
        "completion_review",
    )
    if "enabled" in table and type(table["enabled"]) is not bool:
        raise error_cls("completion_review.enabled must be a boolean")
    if not table.get("enabled", False):
        return
    if integer_fn(table, "max_continuations", 2, 0) > 3:
        raise error_cls("completion_review.max_continuations must be <= 3")
    integer_fn(table, "budget_cents", 10, 0)
    if integer_fn(table, "max_plan_chars", 3000, 500) > 12000:
        raise error_cls("completion_review.max_plan_chars must be <= 12000")
    if integer_fn(table, "max_diff_chars", 6000, 500) > 24000:
        raise error_cls("completion_review.max_diff_chars must be <= 24000")
    if integer_fn(table, "max_output_chars", 2000, 200) > 8000:
        raise error_cls("completion_review.max_output_chars must be <= 8000")
    if integer_fn(table, "max_output_tokens", 256, 64) > 512:
        raise error_cls("completion_review.max_output_tokens must be <= 512")
    integer_fn(table, "status_poll_seconds", 2, 1)
    min_conf = table.get("min_confidence", 0.75)
    if type(min_conf) not in {int, float} or not (0.5 <= float(min_conf) <= 1.0):
        raise error_cls("completion_review.min_confidence must be between 0.5 and 1.0")

    # Model fields are optional: omitting model runs deterministic-only (0-token) checks.
    model = table.get("model")
    if model is not None:
        for key in (
            "model",
            "endpoint",
            "auth_env",
            "provider",
            "region",
            "pricing_evidence",
        ):
            if not isinstance(table.get(key), str) or not str(table[key]).strip():
                raise error_cls(
                    f"completion_review.{key} is required when completion_review.model is set"
                )
        region = str(table["region"]).strip().upper()
        if region in {"UNKNOWN", "UNSPECIFIED", ""} or region in blocked_regions:
            raise error_cls("completion_review.region is blocked by geography policy")
        for price_key in ("input_price", "output_price"):
            val = table.get(price_key)
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(val)
                or val < 0
            ):
                raise error_cls(
                    f"completion_review.{price_key} must be a non-negative number"
                )
