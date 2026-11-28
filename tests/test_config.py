from __future__ import annotations

import sys
from pathlib import Path

import pytest

from dark_factory.config import (
    ConfigError,
    load_config,
    load_operator_endpoint,
    parse_toml_bytes,
)


def test_load_example(tmp_path: Path) -> None:
    src = Path("examples/factory.toml").read_text(encoding="utf-8")
    src = src.replace('state_dir = "./state"', f'state_dir = "{tmp_path}"')
    cfg = parse_toml_bytes(src.encode(), Path("examples/factory.toml").resolve())
    assert cfg.project_name == "dark-factory"
    assert "fake-coder" in cfg.routes
    assert cfg.commands["tracking"].command[0] == str(
        Path(sys.executable).with_name("dark-factory").resolve()
    )


def test_unknown_region_blocked(tmp_path: Path) -> None:
    text = Path("examples/factory.toml").read_text(encoding="utf-8")
    text = text.replace('region = "US"', 'region = "unknown"')
    with pytest.raises(ConfigError, match="unknown processing geography"):
        parse_toml_bytes(text.encode(), Path("examples/factory.toml").resolve())


def test_china_blocked() -> None:
    text = Path("examples/factory.toml").read_text(encoding="utf-8")
    text = text.replace('region = "US"', 'region = "CN"')
    with pytest.raises(ConfigError, match="blocked"):
        parse_toml_bytes(text.encode(), Path("examples/factory.toml").resolve())


def test_missing_file() -> None:
    with pytest.raises(ConfigError):
        load_config("/tmp/does-not-exist-factory.toml")


def test_operator_endpoint_reads_only_runtime_and_normalizes_bind_all(tmp_path):
    profile = tmp_path / "operator.toml"
    profile.write_text('[runtime]\napi_host = "0.0.0.0"\napi_port = 9123\n')
    assert load_operator_endpoint(profile) == "http://127.0.0.1:9123"
    profile.write_text('[runtime]\napi_host = "::1"\napi_port = 9123\n')
    assert load_operator_endpoint(profile) == "http://[::1]:9123"


@pytest.mark.parametrize(
    "extra",
    [
        "[continuation]\nmax_repairs = 2",
        "[continuation]\nmax_repairs = true",
        '[operators]\nhumans = ["greg", "greg"]',
    ],
)
def test_runtime_policy_rejects_implicit_expansion(extra):
    text = Path("examples/factory.toml").read_text() + "\n" + extra
    with pytest.raises(ConfigError):
        parse_toml_bytes(text.encode(), Path("examples/factory.toml").resolve())


def test_continuation_can_be_configured_on_the_simulation_example():
    path = Path("examples/factory.toml").resolve()
    text = path.read_text(encoding="utf-8") + "\n[continuation]\nmax_repairs = 1\n"
    cfg = parse_toml_bytes(text.encode(), path)
    assert cfg.raw["continuation"]["max_repairs"] == 1
    assert all(r.harness == "fake" for r in cfg.routes.values())


def test_quality_observer_requires_explicit_model_evidence_when_enabled():
    path = Path("examples/factory.toml").resolve()
    base = path.read_text(encoding="utf-8")
    disabled = parse_toml_bytes(
        (base + "\n[quality_observer]\nenabled = false\n").encode(), path
    )
    assert disabled.quality_observer == {"enabled": False}

    command = """
[commands.quality-observer]
argv = ["dark-factory", "adapter", "quality-observer"]

[quality_observer]
model = "small-observer-v1"
provider = "fixture"
region = "US"
pricing_evidence = "fixture pricing"
budget_cents = 5
max_input_tokens = 4000
max_output_tokens = 500
"""
    configured = parse_toml_bytes((base + command).encode(), path)
    assert configured.quality_observer["model"] == "small-observer-v1"

    with pytest.raises(ConfigError, match="pricing_evidence"):
        parse_toml_bytes(
            (
                base + command.replace('pricing_evidence = "fixture pricing"\n', "")
            ).encode(),
            path,
        )


def test_trusted_proxy_identity_requires_loopback_and_explicit_mapping():
    path = Path("examples/factory.toml").resolve()
    base = path.read_text(encoding="utf-8")
    configured = parse_toml_bytes(
        base.replace(
            "max_output_bytes = 2000000",
            "max_output_bytes = 2000000\n"
            'trusted_identity_header = "Tailscale-User-Login"\n'
            'trusted_identity_map = { "greg@example.com" = "greg" }',
        ).encode(),
        path,
    )
    assert configured.trusted_identity == (
        "Tailscale-User-Login",
        {"greg@example.com": "greg"},
    )
    with pytest.raises(ConfigError, match="loopback"):
        parse_toml_bytes(
            base.replace('api_host = "127.0.0.1"', 'api_host = "0.0.0.0"')
            .replace(
                "max_output_bytes = 2000000",
                "max_output_bytes = 2000000\n"
                'trusted_identity_header = "Tailscale-User-Login"\n'
                'trusted_identity_map = { "greg@example.com" = "greg" }',
            )
            .encode(),
            path,
        )


def test_notifications_require_https_and_a_notify_command():
    path = Path("examples/factory.toml").resolve()
    base = path.read_text(encoding="utf-8")
    with pytest.raises(ConfigError, match="commands.notify"):
        parse_toml_bytes(
            (
                base
                + '\n[notifications]\nenabled = true\nweb_base_url = "https://factory.example"\n'
            ).encode(),
            path,
        )
    configured = parse_toml_bytes(
        (
            base
            + '\n[commands.notify]\nargv = ["dark-factory", "adapter", "webhook-notify", "--url-env", "NOTIFY_URL"]\n'
            + '\n[notifications]\nenabled = true\nweb_base_url = "https://factory.example"\n'
        ).encode(),
        path,
    )
    assert configured.notifications["enabled"] is True


def test_compose_live_example_has_only_live_routes(monkeypatch) -> None:
    path = Path("examples/compose/factory-live.toml").resolve()
    text = path.read_text(encoding="utf-8")
    text = text.replace("REPLACE_WITH_SOURCE_REVISION", "a" * 40)
    text = text.replace("REPLACE_WITH_DRIVER_SHA256", "b" * 64)
    text = text.replace('path = "/source"', f'path = "{Path.cwd()}"')
    monkeypatch.setenv(
        "COMPOSE_OPERATOR_TOKEN", "operator-test-token-0123456789-abcdefghij"
    )

    cfg = parse_toml_bytes(text.encode(), path)

    assert set(cfg.role_routes) == {"planner", "critic", "coder", "reviewer"}
    assert set(cfg.role_routes.values()) == set(cfg.routes)
    assert all(route.harness == "codex" for route in cfg.routes.values())
    assert all(route.evidence_kind == "live" for route in cfg.routes.values())
