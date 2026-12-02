"""Focused regressions for workstation dogfood discoveries."""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path

import pytest

from dark_factory.adapters.env import linux_bwrap
from dark_factory.profile_init import _detect_harness_binary, init_profile


def _policy(tmp_path: Path) -> dict:
    workspace = tmp_path / "workspace"
    runtime = tmp_path / "runtime"
    workspace.mkdir()
    runtime.mkdir()
    return {
        "workspace": str(workspace),
        "runtime": str(runtime),
        "network": True,
        "writable": [],
        "protected": [],
        "immutable_runtime_files": [],
    }


def test_bwrap_accepts_empty_argument_but_not_empty_executable(tmp_path):
    policy = _policy(tmp_path)
    assert linux_bwrap.sandbox_command(policy, ["echo", ""])[-2:] == ["echo", ""]
    with pytest.raises(ValueError, match="executable"):
        linux_bwrap.sandbox_command(policy, ["", "arg"])


def test_bwrap_binds_external_venv_root(tmp_path):
    policy = _policy(tmp_path)
    venv = tmp_path / "tool-venv"
    binary = venv / "bin" / "tool"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    (venv / "pyvenv.cfg").write_text("")
    argv = linux_bwrap.sandbox_command(policy, [str(binary)])
    assert ["--ro-bind", str(venv), str(venv)] in [
        argv[index : index + 3] for index in range(len(argv) - 2)
    ]


def test_mise_managed_harness_resolves_real_binary(tmp_path, monkeypatch):
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    monkeypatch.setattr("shutil.which", lambda _name: "/opt/mise/shims/claude")
    result = type("Result", (), {"returncode": 0, "stdout": str(binary) + "\n"})()
    monkeypatch.setattr("subprocess.run", lambda *args, **kwargs: result)
    assert _detect_harness_binary("claude-code") == str(binary.resolve())


def test_init_profile_writes_rich_factory_and_worker_profiles(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text("[project]\nname='demo'\n")
    output = tmp_path / "profile" / "factory.toml"
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_harness_binary", lambda _: "/usr/bin/codex"
    )
    monkeypatch.setattr(
        "dark_factory.profile_init._detect_version", lambda *_: "codex-cli 1"
    )
    result = init_profile(
        "acme/demo",
        checkout_path=checkout,
        output_path=output,
        state_dir=tmp_path / "state",
        harness="codex",
    )
    factory = tomllib.loads(output.read_text())
    worker_path = Path(result["worker_profile_path"])
    worker = tomllib.loads(worker_path.read_text())
    assert factory["operators"]["humans"]
    assert factory["sources"]["acme/demo"]["require_live_evidence"] is True
    assert "pyproject.toml" in factory["sources"]["acme/demo"]["protected_paths"]
    assert factory["commands"]["tracking"]["argv"][:3] == [
        os.sys.executable,
        "-m",
        "dark_factory",
    ]
    assert worker["project_id"] == "acme-demo"
    assert worker["worker_id"] == "local-worker"
    assert worker["accounts"]
