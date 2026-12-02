"""Validated deployment bindings; inference identity never chooses an executor."""

from __future__ import annotations

import re
from pathlib import Path

ALLOWED_TOOLCHAIN_ENV = frozenset(
    {
        "CARGO_HOME",
        "RUSTUP_HOME",
        "CARGO_TARGET_DIR",
        "GOPATH",
        "GOMODCACHE",
        "MISE_DATA_DIR",
        "MISE_CONFIG_DIR",
        "NVM_DIR",
        "NODE_PATH",
        "COREPACK_HOME",
        "YARN_CACHE_FOLDER",
        "NPM_CONFIG_CACHE",
    }
)
FORBIDDEN_RO_BIND_PARTS = frozenset(
    {".ssh", ".gnupg", ".aws", ".codex", ".claude", ".netrc", ".kube", ".config"}
)
FORBIDDEN_RO_BIND_ROOTS = frozenset(
    {"/", "/home", "/root", "/proc", "/sys", "/dev", "/var", "/run", "/tmp"}
)


def validate_ro_bind_path(value: str) -> str:
    """Validate an operator-declared read-only toolchain mount path."""
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or "\n" in value
        or "\x00" in value
    ):
        raise ValueError("ro_binds entries must be absolute paths")
    raw_path = Path(value)
    if ".." in raw_path.parts:
        raise ValueError("ro_binds entries cannot contain '..'")
    norm = str(raw_path)
    home = str(Path.home().resolve())
    if norm in FORBIDDEN_RO_BIND_ROOTS or norm == home:
        raise ValueError(f"ro_binds path {norm!r} is too broad")
    parts = set(raw_path.parts)
    if parts & FORBIDDEN_RO_BIND_PARTS:
        raise ValueError(f"ro_binds path {norm!r} targets a sensitive directory")
    return norm


def effective_soft_load(settings: dict) -> float:
    """Return the configured load-shedding threshold for a worker."""
    if "soft_load" in settings:
        return float(settings["soft_load"])
    return round(float(settings.get("max_load", 0.8)) * 0.75, 4)


def validate_deployment(raw, routes):
    from dark_factory.config import ConfigError

    project = raw.get("project", {}).get("id", "")
    if not isinstance(project, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9_-]{2,63}", project
    ):
        raise ConfigError("[project] id is required: a stable lowercase name")
    envs = raw.get("environments", {})
    if not isinstance(envs, dict) or not envs:
        raise ConfigError("project-scoped deployment requires environments")
    for name, recipe in envs.items():
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not isinstance(recipe, dict):
            raise ConfigError("invalid environment identity")
        allowed = {
            "kind",
            "image",
            "binary",
            "cpu",
            "memory_mb",
            "pids",
            "qualification",
            "argv",
            "region",
            "geography_evidence",
            "driver_files",
            "harness_binaries",
            "self_sandbox_binaries",
            "command_binaries",
            "ro_binds",
            "extra_path",
            "toolchain_env",
            "network",
            "daemon_host",
        }
        if set(recipe) - allowed or recipe.get("kind") not in {
            "native",
            "macos-sandbox",
            "oci",
            "command",
        }:
            raise ConfigError("unsupported environment recipe")
        if recipe["kind"] == "oci" and not re.fullmatch(
            r"(?:[a-zA-Z0-9./:_-]+@)?sha256:[a-f0-9]{64}", str(recipe.get("image", ""))
        ):
            raise ConfigError("OCI images must be digest pinned")
        if "network" in recipe and (
            not isinstance(recipe["network"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]+", recipe["network"])
        ):
            raise ConfigError(
                "network must name an explicitly configured project gateway"
            )
        if "daemon_host" in recipe and (
            not isinstance(recipe["daemon_host"], str)
            or not recipe["daemon_host"].startswith("unix:///")
        ):
            raise ConfigError(
                "OCI broker daemon must use an explicitly pinned local Unix socket"
            )
        for field, default in (("cpu", 1), ("memory_mb", 512), ("pids", 128)):
            if (
                type(recipe.get(field, default)) is not int
                or recipe.get(field, default) < 1
            ):
                raise ConfigError(
                    "environment resource limits must be positive integers"
                )
        if recipe["kind"] == "command":
            argv = recipe.get("argv")
            if (
                not isinstance(argv, list)
                or not argv
                or not all(isinstance(v, str) and v for v in argv)
            ):
                raise ConfigError("external sandbox requires a named argv contract")
            files = recipe.get("driver_files", {})
            if (
                not isinstance(files, dict)
                or not files
                or any(
                    not isinstance(k, str)
                    or not k.startswith("/")
                    or not isinstance(v, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", v)
                    for k, v in files.items()
                )
            ):
                raise ConfigError(
                    "external sandbox drivers require pinned file digests"
                )
        for key in ("harness_binaries", "command_binaries"):
            values = recipe.get(key, {})
            if not isinstance(values, dict) or any(
                not isinstance(v, str) or not v.startswith("/") for v in values.values()
            ):
                raise ConfigError("environment binary overrides must be absolute paths")
        self_sandbox = recipe.get("self_sandbox_binaries", [])
        if (
            not isinstance(self_sandbox, list)
            or any(
                not isinstance(v, str) or not v.startswith("/") for v in self_sandbox
            )
            or len(set(self_sandbox)) != len(self_sandbox)
        ):
            raise ConfigError("self-sandbox binaries must be unique absolute paths")
        if self_sandbox and recipe["kind"] != "command":
            raise ConfigError("self-sandbox binaries require a command environment")
        ro_binds = recipe.get("ro_binds", [])
        if not isinstance(ro_binds, list) or len(set(ro_binds)) != len(ro_binds):
            raise ConfigError("ro_binds must be a list of unique absolute paths")
        for item in ro_binds:
            try:
                validate_ro_bind_path(item)
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        if ro_binds and recipe["kind"] != "command":
            raise ConfigError("ro_binds require a command environment")
        extra_path = recipe.get("extra_path", [])
        if (
            not isinstance(extra_path, list)
            or len(set(extra_path)) != len(extra_path)
            or any(
                not isinstance(v, str)
                or not v.startswith("/")
                or ":" in v
                or "\n" in v
                or ".." in Path(v).parts
                for v in extra_path
            )
        ):
            raise ConfigError("extra_path must be unique absolute directory paths")
        if extra_path and recipe["kind"] != "command":
            raise ConfigError("extra_path requires a command environment")
        toolchain_env = recipe.get("toolchain_env", {})
        if not isinstance(toolchain_env, dict) or any(
            not isinstance(k, str)
            or k not in ALLOWED_TOOLCHAIN_ENV
            or not isinstance(v, str)
            or not v
            or "\n" in v
            or "\x00" in v
            for k, v in toolchain_env.items()
        ):
            raise ConfigError(
                "toolchain_env keys must be allow-listed non-secret toolchain variables"
            )
        if toolchain_env and recipe["kind"] != "command":
            raise ConfigError("toolchain_env requires a command environment")
        if recipe.get("command_binaries") and recipe["kind"] != "oci":
            raise ConfigError(
                "portable command binaries require a digest-pinned OCI image"
            )
    roles = raw.get("role_routes", {})
    if not isinstance(roles, dict) or set(roles) != {
        "planner",
        "critic",
        "coder",
        "reviewer",
    }:
        raise ConfigError("pin all four role_routes explicitly")
    from dark_factory.adapters.harness.registry import adapter_for

    bindings = {}
    for route in routes.values():
        if route.project_id != project or route.environment not in envs:
            raise ConfigError("route project/environment binding mismatch")
        if route.account_kind not in {"api", "subscription", "simulation"}:
            raise ConfigError("route account_kind must be explicit")
        if route.harness == "fake" and route.account_kind != "simulation":
            raise ConfigError("fake accounts are simulation only")
        if route.harness != "fake" and not route.auth_env:
            raise ConfigError("project routes require explicit external credentials")
        if route.harness != "fake" and not route.auth_env.startswith(
            project.upper().replace("-", "_") + "_"
        ):
            raise ConfigError("credential references must be project namespaced")
        if route.harness == "claude-code" and route.account_kind != "subscription":
            raise ConfigError("Claude Code requires a subscription account")
        if route.harness == "codex" and route.account_kind != "subscription":
            raise ConfigError("Codex requires a subscription account")
        if route.harness == "agy" and route.account_kind != "api":
            raise ConfigError("AGY requires a Gemini API account")
        if route.harness == "pi" and route.account_kind != "api":
            raise ConfigError(
                "this Pi adapter requires an API account; subscriptions use their native CLI adapter"
            )
        if route.auth_env:
            identity = (route.provider, route.billing_account, route.account_kind)
            if route.auth_env in bindings and bindings[route.auth_env] != identity:
                raise ConfigError(
                    "one credential reference cannot name different accounts"
                )
            bindings[route.auth_env] = identity
        recipe = envs[route.environment]
        if route.harness != "fake" and recipe["kind"] == "native":
            raise ConfigError(
                "real harnesses always require isolation, even with simulation evidence"
            )
        if route.evidence_kind == "live":
            if recipe["kind"] == "oci" and not recipe.get("network"):
                raise ConfigError(
                    "live OCI inference requires a project-owned internal gateway network"
                )
            if recipe["kind"] == "native" or not recipe.get("qualification"):
                raise ConfigError(
                    "live routes require an explicitly qualified isolated environment"
                )
            if (
                not recipe.get("region")
                or recipe["region"].upper() in {"UNKNOWN", "CN", "CHINA", "PRC"}
                or not recipe.get("geography_evidence")
            ):
                raise ConfigError(
                    "execution geography must be pinned independently of inference"
                )
    for role, rid in roles.items():
        if rid not in routes or role not in adapter_for(routes[rid].harness).roles:
            raise ConfigError("role route lacks harness capability")
        if routes[rid].role != role and not (
            routes[rid].harness == "fake" and routes[rid].evidence_kind == "simulation"
        ):
            raise ConfigError(
                "only a simulation fake route may serve another configured role"
            )
    if raw.get("operators", {}).get("require_distinct_reviewer_model", False):
        coder = routes[roles["coder"]]
        rem_id = raw.get("remediation", {}).get("default_route") or coder.id
        remediator = routes[rem_id]
        reviewer = routes[roles["reviewer"]]
        for contributor, label in ((coder, "coder"), (remediator, "remediator")):
            if (contributor.provider, contributor.model) == (
                reviewer.provider,
                reviewer.model,
            ) and not (
                contributor.harness == "fake"
                and contributor.evidence_kind == "simulation"
                and reviewer.harness == "fake"
                and reviewer.evidence_kind == "simulation"
            ):
                raise ConfigError(
                    f"reviewer route must use a distinct model from {label}"
                )
    workers = raw.get("workers", {})
    # A simulation-only profile runs with the in-process worker; any real route
    # needs separately registered, individually credentialed workers.
    needs_workers = any(r.account_kind != "simulation" for r in routes.values())
    if not isinstance(workers, dict) or (needs_workers and not workers):
        raise ConfigError(
            "project-scoped deployments require separately registered workers"
        )
    refs = set()
    for name, item in workers.items():
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]+", name)
            or not isinstance(item, dict)
            or not {"token_env", "environments"} <= set(item)
            or set(item)
            - {
                "token_env",
                "environments",
                "lease_seconds",
                "labels",
                "exclusive_labels",
                "max_parallel",
                "max_load",
                "soft_load",
                "min_free_gb",
                "secrets",
                "allow_network",
            }
        ):
            raise ConfigError("worker requires token_env and environments")
        ref = item["token_env"]
        if (
            not isinstance(ref, str)
            or not re.fullmatch(r"[A-Z][A-Z0-9_]*", ref)
            or ref in refs
        ):
            raise ConfigError("workers require distinct external credentials")
        refs.add(ref)
        for key in ("labels", "exclusive_labels", "secrets"):
            values = item.get(key, [])
            if not isinstance(values, list) or not all(
                isinstance(value, str) and value for value in values
            ):
                raise ConfigError(f"worker {name} {key} must be a list of names")
        if not set(item.get("exclusive_labels", [])) <= set(item.get("labels", [])):
            raise ConfigError("worker exclusive_labels must also be advertised labels")
        if "allow_network" in item and type(item["allow_network"]) is not bool:
            raise ConfigError("worker allow_network must be a boolean")
        if (
            type(item.get("max_parallel", 1)) is not int
            or not 1 <= item.get("max_parallel", 1) <= 32
        ):
            raise ConfigError("worker max_parallel must be between 1 and 32")
        if (
            type(item.get("max_load", 0.8)) not in {int, float}
            or not 0 < item.get("max_load", 0.8) <= 4
        ):
            raise ConfigError("worker max_load must be between 0 and 4")
        soft_load = (
            item["soft_load"] if "soft_load" in item else effective_soft_load(item)
        )
        if (
            type(soft_load) not in {int, float}
            or soft_load <= 0
            or soft_load > item.get("max_load", 0.8)
        ):
            raise ConfigError(
                "worker soft_load must be positive and no greater than max_load"
            )
        if (
            type(item.get("min_free_gb", 2)) not in {int, float}
            or item.get("min_free_gb", 2) < 0
        ):
            raise ConfigError("worker min_free_gb must be non-negative")
        secret_classes = raw.get("secret_classes", {})
        if any(
            secret_classes.get(value) == "signing" for value in item.get("secrets", [])
        ):
            raise ConfigError(
                "signing secrets are stage-only and cannot be granted to coding workers"
            )
        if (
            type(item.get("lease_seconds", 30)) is not int
            or not 30 <= item.get("lease_seconds", 30) <= 300
        ):
            raise ConfigError("worker lease_seconds must be between 30 and 300")
        choices = item["environments"]
        if (
            not isinstance(choices, list)
            or not choices
            or any(e not in envs for e in choices)
        ):
            raise ConfigError("worker environment is not configured")
    reserved = refs | {raw.get("runtime", {}).get("operator_token_env")}
    if any(r.auth_env and r.auth_env in reserved for r in routes.values()):
        raise ConfigError(
            "inference credentials cannot use worker/operator credential references"
        )
    return project


OVERRIDABLE_ROLES = frozenset({"planner", "critic", "coder", "remediator", "reviewer"})


def validate_route_overrides(cfg, overrides):
    """Validate per-root stage route overrides against the operator-approved catalog."""
    from dark_factory.adapters.harness.registry import adapter_for
    from dark_factory.control.base import ControllerError

    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise ControllerError("route_overrides must be a JSON object")
    clean = {}
    for role, route_id in overrides.items():
        if role not in OVERRIDABLE_ROLES:
            raise ControllerError(f"unsupported stage role {role!r}")
        if not isinstance(route_id, str) or route_id not in cfg.routes:
            raise ControllerError(
                f"unknown or unapproved route {route_id!r} for {role}"
            )
        route = cfg.routes[route_id]
        cap = "coder" if role == "remediator" else role
        if cap not in adapter_for(route.harness).roles:
            raise ControllerError(f"route {route_id!r} lacks {role} capability")
        is_sim_fake = route.harness == "fake" and route.evidence_kind == "simulation"
        if role == "remediator":
            if route.role != "coder" and not is_sim_fake:
                raise ControllerError(
                    f"remediator route {route_id!r} must be a coder route"
                )
        elif route.role != role and not is_sim_fake:
            raise ControllerError(
                f"route {route_id!r} is configured for {route.role}, not {role}"
            )
        clean[role] = route_id
    if cfg.raw.get("operators", {}).get("require_distinct_reviewer_model", False):
        resolved = effective_routes(cfg, clean)
        coder = cfg.routes[resolved["coder"]]
        remediator = cfg.routes[resolved["remediator"]]
        reviewer = cfg.routes[resolved["reviewer"]]
        for contributor, label in ((coder, "coder"), (remediator, "remediator")):
            if (contributor.provider, contributor.model) == (
                reviewer.provider,
                reviewer.model,
            ) and not (
                contributor.harness == "fake"
                and contributor.evidence_kind == "simulation"
                and reviewer.harness == "fake"
                and reviewer.evidence_kind == "simulation"
            ):
                raise ControllerError(
                    f"reviewer route must use a distinct model from {label}"
                )
    return clean


def effective_routes(cfg, overrides=None):
    """Effective route id per stage, combining defaults and validated overrides."""
    overrides = overrides or {}
    coder_id = overrides.get("coder") or cfg.role_routes["coder"]
    remediator_id = (
        overrides.get("remediator") or cfg.remediation.get("default_route") or coder_id
    )
    return {
        "planner": overrides.get("planner") or cfg.role_routes["planner"],
        "critic": overrides.get("critic") or cfg.role_routes["critic"],
        "coder": coder_id,
        "remediator": remediator_id,
        "reviewer": overrides.get("reviewer") or cfg.role_routes["reviewer"],
    }


def permitted_routes_by_role(cfg):
    """Approved route IDs eligible for each stage role."""
    from dark_factory.adapters.harness.registry import adapter_for

    by_role = {}
    for role in ("planner", "critic", "coder", "remediator", "reviewer"):
        cap = "coder" if role == "remediator" else role
        ids = []
        for rid, route in cfg.routes.items():
            if cap not in adapter_for(route.harness).roles:
                continue
            is_sim_fake = (
                route.harness == "fake" and route.evidence_kind == "simulation"
            )
            if role == "remediator":
                if route.role != "coder" and not is_sim_fake:
                    continue
            elif route.role != role and not is_sim_fake:
                continue
            ids.append(rid)
        by_role[role] = ids
    return by_role


def selected_route(cfg, role, overrides=None):
    """Resolve one stage route through the single effective-route mapping."""
    if overrides and role in overrides:
        return cfg.routes.get(overrides[role])
    resolved = effective_routes(cfg, overrides)
    return cfg.routes.get(resolved[role])


def recipe_for(cfg, route):
    return cfg.environments[
        route["environment"]
        if route
        else cfg.routes[cfg.role_routes["coder"]].environment
    ]
