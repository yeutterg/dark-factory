"""Google Antigravity CLI protocol and isolation contract, without inference."""

from __future__ import annotations

import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from dark_factory.adapters.env.native import process_environment
from dark_factory.adapters.env.registry import OciEnvironment
from dark_factory.adapters.harness.antigravity import (
    AntigravityHarness,
    agy_environment,
    validate_agy_route,
)
from dark_factory.config import Route

MODEL = "gemini-3.8-flash-high"
RATES = {"input": 0.3, "output": 1.2, "cache_read": 0.006, "cache_write": 0.0}


def events(workspace: Path):
    usage = {
        "input_tokens": 100_000,
        "output_tokens": 10_000,
        "thinking_tokens": 5_000,
        "cache_read_tokens": 200_000,
        "total_tokens": 110_000,
    }
    return [
        {
            "event": "init",
            "conversation_id": "conversation-1",
            "init": {
                "cwd": str(workspace.resolve()),
                "tools": ["run_command", "write_to_file"],
                "permission_mode": "always-proceed",
                "model": MODEL,
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conversation-1",
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "Fixture answer",
                "usage": usage,
            },
        },
        {
            "event": "result",
            "result": {
                "conversation_id": "conversation-1",
                "status": "SUCCESS",
                "response": "Fixture answer\n",
                "duration_seconds": 0.1,
                "num_turns": 1,
                "usage": usage,
            },
        },
    ]


def fixture_binary(tmp_path: Path, stream: list[dict], tail: str = "") -> str:
    path = tmp_path / "agy-fixture"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        "assert '--output-format' in sys.argv and 'stream-json' in sys.argv\n"
        "assert '--input-format' in sys.argv and '--disable-slash-commands' in sys.argv\n"
        "assert '--dangerously-skip-permissions' in sys.argv\n"
        "assert sys.argv[sys.argv.index('--mode') + 1] == 'auto'\n"
        f"assert sys.argv[sys.argv.index('--model') + 1] == {MODEL!r}\n"
        "assert os.environ['GEMINI_API_KEY'] == 'fixture-google-key'\n"
        "assert os.environ['GOOGLE_GEMINI_BASE_URL'] == 'https://generativelanguage.googleapis.com'\n"
        "assert 'WRONG_GOOGLE_TOKEN' not in os.environ\n"
        "settings = pathlib.Path(os.environ['HOME']) / '.gemini/antigravity-cli/settings.json'\n"
        "config = json.loads(settings.read_text())\n"
        "assert config['modelProvider'] == 'gemini'\n"
        "assert set(config['permissions']['deny']) == {'read_url(*)', 'execute_url(*)', 'mcp(*)'}\n"
        "message = json.loads(sys.stdin.read())\n"
        "assert message == {'event':'user','message':{'content':'Factory brief'}}\n"
        f"stream = {stream!r}\n"
        "for item in stream: print(json.dumps(item), flush=True)\n" + tail
    )
    path.chmod(0o700)
    return str(path)


def options(tmp_path: Path, evidence_kind: str = "live") -> dict:
    runtime = tmp_path / "runtime"
    env = process_environment(runtime)
    env.update(
        FACTORY_GOOGLE_KEY="fixture-google-key",
        WRONG_GOOGLE_TOKEN="must-not-inherit",
    )
    return {
        "runtime": str(runtime),
        "env": env,
        "prefix": ["/usr/bin/env"],
        "route": {
            "model": MODEL,
            "provider": "google-gemini-api",
            "endpoint": "https://generativelanguage.googleapis.com",
            "auth_env": "FACTORY_GOOGLE_KEY",
            "api": "",
            "effort": "high",
            "evidence_kind": evidence_kind,
            "pricing": RATES,
            "pricing_evidence": "fixture rates",
        },
        "role": "coder",
        "timeout_seconds": 2,
        "max_output_bytes": 100_000,
        "budget_cents": 100,
    }


def run(tmp_path: Path, stream: list[dict], tail: str = ""):
    harness = AntigravityHarness(fixture_binary(tmp_path, stream, tail))
    list(harness.start("Factory brief", tmp_path, options(tmp_path)))
    return harness.wait()


def test_api_environment_does_not_inherit_google_credentials(tmp_path):
    env = agy_environment(
        {
            **process_environment(tmp_path / "runtime"),
            "GEMINI_API_KEY": "wrong",
            "GOOGLE_API_KEY": "wrong",
            "AGY_ADC_AUTH": "true",
        },
        "approved",
        "https://generativelanguage.googleapis.com",
    )
    assert env["GEMINI_API_KEY"] == "approved"
    assert "GOOGLE_API_KEY" not in env and "AGY_ADC_AUTH" not in env


def test_oci_boundary_forwards_only_declared_agy_environment(tmp_path):
    recipe = {
        "kind": "oci",
        "image": "sha256:" + "a" * 64,
        "cpu": 1,
        "memory_mb": 128,
        "pids": 32,
    }
    environment = OciEnvironment(
        tmp_path / "workspaces",
        recipe,
        {"harness": "agy", "auth_env": "FACTORY_GOOGLE_KEY"},
    )
    prepared = environment.prepare("task")
    prefix = environment.prefix(
        prepared,
        tmp_path / "container-runtime",
        network=False,
        writable=["."],
        protected=[],
    )
    forwarded = {
        prefix[index + 1] for index, value in enumerate(prefix) if value == "--env"
    }
    assert {
        "FACTORY_GOOGLE_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "NO_COLOR",
    } <= forwarded
    assert "GOOGLE_API_KEY" not in forwarded and "AGY_ADC_AUTH" not in forwarded


def test_success_binds_route_and_estimates_cost(tmp_path):
    result = run(tmp_path, events(tmp_path))
    assert result.ok and result.output == "Fixture answer\n"
    assert result.session_id == "conversation-1"
    assert result.cost_cents == 5  # 4.32 cents, conservatively rounded.
    assert result.usage["billing_method"] == "gemini-api"
    assert result.usage["cost_status"] == "client-estimate-not-provider-bill"
    assert not (
        tmp_path / "runtime/home/.gemini/antigravity-cli/settings.json"
    ).exists()


@pytest.mark.parametrize(
    "change,reason",
    [
        (lambda stream: stream[0]["init"].update(model="other"), "model differs"),
        (
            lambda stream: stream[-1]["result"].update(
                conversation_id="other-conversation"
            ),
            "identity changed",
        ),
        (lambda stream: stream[-1]["result"].update(status="ERROR"), "successfully"),
        (lambda stream: stream[-1]["result"].update(usage={}), "invalid AGY usage"),
        (lambda stream: stream.append(stream[-1]), "followed its terminal result"),
    ],
)
def test_invalid_stream_cannot_pass(tmp_path, change, reason):
    stream = deepcopy(events(tmp_path))
    change(stream)
    result = run(tmp_path, stream)
    assert not result.ok and reason in result.error
    assert result.cost_cents >= 100


@pytest.mark.parametrize(
    "relative",
    [
        ".agents/hooks.json",
        ".agents/mcp_config.json",
        ".agents/plugins/example/plugin.json",
        ".agents/plugins.json",
    ],
)
def test_workspace_executable_customizations_fail_closed(tmp_path, relative):
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
    with pytest.raises(ValueError, match="executable customization"):
        list(
            AntigravityHarness().start(
                "Factory brief", tmp_path, options(tmp_path, "simulation")
            )
        )


def test_live_route_validation_and_isolation(tmp_path):
    route = Route(
        id="agy",
        model=MODEL,
        harness="agy",
        harness_version="pinned",
        provider="google-gemini-api",
        endpoint="https://generativelanguage.googleapis.com",
        billing_account="account",
        region="US",
        role="coder",
        auth_env="FACTORY_GOOGLE_KEY",
        evidence_kind="live",
        pricing=RATES,
        pricing_evidence="fixture rates",
    )
    validate_agy_route(vars(route))
    opts = options(tmp_path)
    opts["prefix"] = []
    with pytest.raises(ValueError, match="isolated execution environment"):
        list(AntigravityHarness().start("Factory brief", tmp_path, opts))
    route.pricing = {}
    with pytest.raises(ValueError, match="pinned positive pricing"):
        validate_agy_route(vars(route))


def test_worker_pins_agy_version(tmp_path):
    from dark_factory.worker import Worker

    binary = tmp_path / "agy-version"
    binary.write_text(f"#!{sys.executable}\nprint('agy 1.5.8')\n")
    binary.chmod(0o700)
    cfg = SimpleNamespace(
        execution={"agy_binary": str(binary)},
        source_path=tmp_path / "factory.toml",
        state_dir=tmp_path / "state",
    )
    worker = Worker(cfg, None, None)
    assert isinstance(
        worker._harness({"harness": "agy", "harness_version": "agy 1.5.8"}),
        AntigravityHarness,
    )
    with pytest.raises(RuntimeError, match="version differs"):
        worker._harness({"harness": "agy", "harness_version": "wrong"})
