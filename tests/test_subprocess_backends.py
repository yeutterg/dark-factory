"""Tests for switchable direct, Herdr, and Rex subprocess runner backends."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
from pathlib import Path

import pytest
from test_external_work import a_plan, build
from test_loop import cfg_for

from dark_factory.config import ConfigError, parse_toml_bytes
from dark_factory.controller import ControllerError
from dark_factory.mcp import definitions
from dark_factory.operator_commands import COMMANDS
from dark_factory.preflight import inspect_configuration
from dark_factory.resume_policy import categorize, is_interruption
from dark_factory.runner import (
    CommandRunner,
    OutputLimitExceeded,
    RunnerCancelled,
    RunnerError,
    RunnerTimeout,
)
from dark_factory.subprocess_backends import (
    HerdrBackend,
    RexBackend,
)
from dark_factory.worker import Worker


def _write_fake_herdr(
    tmp_path: Path, *, online: bool = True, die_immediately: bool = False
) -> tuple[Path, Path]:
    log = tmp_path / "herdr-calls.jsonl"
    state = tmp_path / "herdr-panes.json"
    state.write_text("{}")
    script = tmp_path / "fake-herdr"
    script.write_text(
        f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

log = Path({str(log)!r})
state_path = Path({str(state)!r})
args = sys.argv[1:]
with log.open("a") as fp:
    fp.write(json.dumps({{"argv": args}}) + "\\n")

# Strip leading --session / --machine flags.
i = 0
while i < len(args) and args[i] in {{"--session", "--machine"}}:
    i += 2
cmd = args[i:]

if cmd[:1] == ["status"]:
    if not {online!r}:
        sys.stderr.write("server offline\\n")
        raise SystemExit(1)
    print(json.dumps({{"running": True}}))
    raise SystemExit(0)

panes = json.loads(state_path.read_text())
if cmd[:2] == ["pane", "split"]:
    pid = f"pane_{{len(panes) + 1}}"
    panes[pid] = {{"alive": True}}
    state_path.write_text(json.dumps(panes))
    print(json.dumps({{"pane_id": pid}}))
    raise SystemExit(0)
if cmd[:2] == ["pane", "run"]:
    pane_id = cmd[2]
    shim_cmd = cmd[3:]
    if {die_immediately!r}:
        panes[pane_id] = {{"alive": False}}
        state_path.write_text(json.dumps(panes))
        raise SystemExit(0)
    subprocess.Popen(
        shim_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    raise SystemExit(0)
if cmd[:2] == ["pane", "rename"]:
    raise SystemExit(0)
if cmd[:2] == ["pane", "get"]:
    pane_id = cmd[2]
    if panes.get(pane_id, {{}}).get("alive"):
        print(json.dumps({{"pane_id": pane_id}}))
        raise SystemExit(0)
    raise SystemExit(1)
if cmd[:2] == ["pane", "close"]:
    pane_id = cmd[2]
    panes[pane_id] = {{"alive": False, "closed": True}}
    state_path.write_text(json.dumps(panes))
    raise SystemExit(0)
raise SystemExit(0)
"""
    )
    os.chmod(script, stat.S_IRWXU)
    return script, log


def _write_fake_rex(
    tmp_path: Path, *, online: bool = True, die_immediately: bool = False
) -> tuple[Path, Path]:
    log = tmp_path / "rex-calls.jsonl"
    state = tmp_path / "rex-blocks.json"
    state.write_text("{}")
    script = tmp_path / "fake-rex"
    script.write_text(
        f"""#!{sys.executable}
import json, subprocess, sys
from pathlib import Path

log = Path({str(log)!r})
state_path = Path({str(state)!r})
args = sys.argv[1:]
with log.open("a") as fp:
    fp.write(json.dumps({{"argv": args}}) + "\\n")

# Strip global flags (-S <server>, --autostart=...).
i = 0
while i < len(args):
    if args[i] == "-S":
        i += 2
    elif args[i].startswith("--autostart"):
        i += 1
    else:
        break
cmd = args[i:]

if cmd[:2] == ["server", "status"]:
    if not {online!r}:
        sys.stderr.write("rex server not running\\n")
        raise SystemExit(1)
    print(json.dumps({{"running": True}}))
    raise SystemExit(0)

blocks = json.loads(state_path.read_text())
if cmd[:2] == ["session", "new"]:
    print(json.dumps({{"session": cmd[2] if len(cmd) > 2 else "dark-factory"}}))
    raise SystemExit(0)
if cmd[:1] == ["run"]:
    sep = cmd.index("--")
    shim_cmd = cmd[sep + 1:]
    bid = f"blk_{{len(blocks) + 1}}"
    blocks[bid] = {{"alive": not {die_immediately!r}}}
    state_path.write_text(json.dumps(blocks))
    if not {die_immediately!r}:
        subprocess.Popen(
            shim_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    print(json.dumps({{"block": {{"id": bid}}}}))
    raise SystemExit(0)
if cmd[:2] == ["block", "inspect"]:
    bid = cmd[2]
    if blocks.get(bid, {{}}).get("alive"):
        print(json.dumps({{"id": bid}}))
        raise SystemExit(0)
    raise SystemExit(1)
if cmd[:2] == ["block", "close"]:
    bid = cmd[2]
    blocks[bid] = {{"alive": False, "closed": True}}
    state_path.write_text(json.dumps(blocks))
    raise SystemExit(0)
raise SystemExit(0)
"""
    )
    os.chmod(script, stat.S_IRWXU)
    return script, log


def test_subprocess_config_validation(tmp_path):
    cfg = cfg_for(tmp_path / "state")
    raw = Path(cfg.source_path).read_text()

    assert cfg.subprocess["backend"] == "direct"
    assert cfg.subprocess["scope"] == "attempts"
    assert cfg.subprocess["keep_open"] is False

    valid = parse_toml_bytes(
        (
            raw
            + '\n[execution.subprocess]\nbackend = "rex"\nscope = "attempts"\nkeep_open = false\n'
            + '[execution.subprocess.rex]\nsession = "df-test"\nserver = "build-box"\nautostart = true\n'
        ).encode(),
        cfg.source_path,
    )
    assert valid.subprocess["backend"] == "rex"
    assert valid.subprocess["rex"]["server"] == "build-box"
    assert valid.subprocess["rex"]["autostart"] is True

    with pytest.raises(ConfigError, match="backend must be"):
        parse_toml_bytes(
            (raw + '\n[execution.subprocess]\nbackend = "tmux"\n').encode(),
            cfg.source_path,
        )
    with pytest.raises(ConfigError, match="scope must be"):
        parse_toml_bytes(
            (raw + '\n[execution.subprocess]\nscope = "invalid"\n').encode(),
            cfg.source_path,
        )


@pytest.mark.parametrize("kind", ["herdr", "rex"])
def test_multiplexer_backends_execute_preserve_streams_redact_secrets_and_close(
    tmp_path, kind
):
    if kind == "herdr":
        binary, log = _write_fake_herdr(tmp_path, online=True)
        backend = HerdrBackend(binary=str(binary), session="df-sess", keep_open=False)
    else:
        binary, log = _write_fake_rex(tmp_path, online=True)
        backend = RexBackend(
            binary=str(binary), session="df-sess", server="my-rex", keep_open=False
        )

    health = backend.check_health()
    assert health["available"] is True
    assert health["server_reachable"] is True

    secret_val = "sk-super-secret-token-987654321"
    handles = []
    pids = []
    streamed = []

    runner = CommandRunner(tmp_path, max_output_bytes=100_000, backend=backend)
    code, stdout, stderr = runner.supervise(
        [
            sys.executable,
            "-c",
            "import json, os, sys; data = sys.stdin.read(); "
            "print(json.dumps({'stdin': data, 'has_secret': bool(os.environ.get('TEST_SECRET'))})); "
            "sys.stderr.write('err-line\\n')",
        ],
        b'{"hello":"world"}',
        10,
        tmp_path,
        {**os.environ, "TEST_SECRET": secret_val},
        on_start=pids.append,
        on_handle=handles.append,
        on_output=lambda stream, chunk: streamed.append((stream, chunk)),
        runtime_dir=tmp_path / "rt",
        label="att_1:coder",
        redactions=[secret_val],
    )
    assert code == 0
    assert json.loads(stdout.decode()) == {
        "stdin": '{"hello":"world"}',
        "has_secret": True,
    }
    assert b"err-line" in stderr
    assert len(pids) == 1 and pids[0] > 0
    assert len(handles) == 1 and handles[0].backend == kind and handles[0].target_id
    assert any(s == "stdout" for s, _ in streamed)

    # Secrets never appear in any multiplexer CLI invocation arguments.
    calls = [json.loads(line)["argv"] for line in log.read_text().splitlines()]
    flat = " ".join(" ".join(argv) for argv in calls)
    assert secret_val not in flat
    # Pane/block was automatically closed on completion.
    if kind == "herdr":
        assert any("close" in argv for argv in calls)
    else:
        assert any(argv[-2:] == ["close", handles[0].target_id] for argv in calls)
        assert any("-S" in argv and "my-rex" in argv for argv in calls)


@pytest.mark.parametrize("kind", ["herdr", "rex"])
def test_multiplexer_timeout_cancel_output_limit_and_disconnect(tmp_path, kind):
    dead_dir = tmp_path / "dead"
    dead_dir.mkdir(exist_ok=True)
    if kind == "herdr":
        binary, _ = _write_fake_herdr(tmp_path, online=True)
        backend = HerdrBackend(binary=str(binary))
        dead_bin, _ = _write_fake_herdr(dead_dir, online=True, die_immediately=True)
        dead_backend = HerdrBackend(binary=str(dead_bin))
    else:
        binary, _ = _write_fake_rex(tmp_path, online=True)
        backend = RexBackend(binary=str(binary))
        dead_bin, _ = _write_fake_rex(dead_dir, online=True, die_immediately=True)
        dead_backend = RexBackend(binary=str(dead_bin))

    # Timeout raises RunnerTimeout.
    with pytest.raises(RunnerTimeout):
        CommandRunner(tmp_path, 10_000, backend=backend).supervise(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            b"",
            0.4,
            tmp_path,
            dict(os.environ),
            runtime_dir=tmp_path / "rt-to",
        )

    # Cancel raises RunnerCancelled.
    stop_flag = threading.Event()
    threading.Timer(0.25, stop_flag.set).start()
    with pytest.raises(RunnerCancelled):
        CommandRunner(tmp_path, 10_000, backend=backend).supervise(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            b"",
            5,
            tmp_path,
            dict(os.environ),
            should_stop=stop_flag.is_set,
            runtime_dir=tmp_path / "rt-cancel",
        )

    # Output limit raises OutputLimitExceeded.
    with pytest.raises(OutputLimitExceeded):
        CommandRunner(tmp_path, 200, backend=backend).supervise(
            [sys.executable, "-c", "print('x' * 5000)"],
            b"",
            5,
            tmp_path,
            dict(os.environ),
            runtime_dir=tmp_path / "rt-lim",
        )

    # Unexpected pane/block disappearance classifies cleanly as worker_lost interruption.
    with pytest.raises(RunnerError, match="worker interrupted") as exc_info:
        CommandRunner(tmp_path, 10_000, backend=dead_backend).supervise(
            [sys.executable, "-c", "print('hi')"],
            b"",
            5,
            tmp_path,
            dict(os.environ),
            runtime_dir=tmp_path / "rt-dead",
        )
    assert is_interruption(str(exc_info.value), False, "execution") is True
    assert categorize(str(exc_info.value), False) == "worker_lost"


def test_runtime_switching_between_direct_herdr_and_rex_and_worker_execution(tmp_path):
    for d in ("h", "r", "r_off"):
        (tmp_path / d).mkdir(exist_ok=True)
    herdr_bin, herdr_log = _write_fake_herdr(tmp_path / "h", online=True)
    rex_bin, rex_log = _write_fake_rex(tmp_path / "r", online=True)
    offline_rex, _ = _write_fake_rex(tmp_path / "r_off", online=False)

    cfg, store, ctrl = build(tmp_path / "factory")
    cfg.execution["subprocess"] = {
        "backend": "direct",
        "scope": "attempts",
        "keep_open": False,
        "herdr": {"binary": str(herdr_bin), "session": "df"},
        "rex": {"binary": str(rex_bin), "session": "df", "autostart": False},
    }
    try:
        # Operator-only command: NOT exposed via MCP and contributor=False.
        assert "subprocess_backend" not in {t["name"] for t in definitions()}
        assert COMMANDS["subprocess-backend"].contributor is False

        # Initially direct.
        st = ctrl.subprocess_backend_status()
        assert st["active"] == "direct"
        assert st["backends"]["herdr"]["server_reachable"] is True
        assert st["backends"]["rex"]["server_reachable"] is True

        # Switch to herdr and run a factory work item end-to-end (checks run via herdr).
        switched = ctrl.set_subprocess_backend("herdr", "human-tester")
        assert switched["active"] == "herdr"
        assert ctrl.status()["dispatch"]["subprocess_backend"] == "herdr"

        actor = "contributor:agy-main"
        wid = ctrl.work_start(
            cfg.repositories[0], 71, actor, "Herdr run", "", execution_mode="factory"
        )["work_item_id"]
        ctrl.work_plan(wid, actor, a_plan())
        worker = Worker(cfg, store, ctrl, "w")
        worker.run_loop(2)
        ctrl.approve(wid, "human-tester")
        worker.run_loop()
        assert ctrl.work_status(wid, actor)["status"] == "awaiting_review"
        assert herdr_log.is_file() and "pane" in herdr_log.read_text()

        # Switch to rex server and run another work item (checks run via rex).
        switched_rex = ctrl.set_subprocess_backend("rex", "human-tester")
        assert switched_rex["active"] == "rex"
        wid2 = ctrl.work_start(
            cfg.repositories[0], 72, actor, "Rex run", "", execution_mode="factory"
        )["work_item_id"]
        ctrl.work_plan(wid2, actor, a_plan())
        worker.run_loop(2)
        ctrl.approve(wid2, "human-tester")
        worker.run_loop()
        assert ctrl.work_status(wid2, actor)["status"] == "awaiting_review"
        assert rex_log.is_file() and "run" in rex_log.read_text()

        # Preflight reports subprocess-backend health accurately.
        cfg.execution["subprocess"]["backend"] = "rex"
        pre = inspect_configuration(cfg)
        sub_check = next(c for c in pre["checks"] if c["name"] == "subprocess-backend")
        assert sub_check["passed"] is True

        # Offline server refuses switching.
        cfg.execution["subprocess"]["rex"]["binary"] = str(offline_rex)
        with pytest.raises(ControllerError, match="cannot switch to rex"):
            ctrl.set_subprocess_backend("rex", "human-tester")

        # Switching back to direct always works.
        assert (
            ctrl.set_subprocess_backend("direct", "human-tester")["active"] == "direct"
        )
    finally:
        store.close()


def test_rex_backend_reuses_existing_session_without_duplicating(tmp_path):
    log = tmp_path / "rex-reuse.jsonl"
    script = tmp_path / "fake-rex-reuse"
    script.write_text(
        f"""#!{sys.executable}
import json, subprocess, sys
from pathlib import Path

log = Path({str(log)!r})
args = sys.argv[1:]
with log.open("a") as fp:
    fp.write(json.dumps({{"argv": args}}) + "\\n")

i = 0
while i < len(args):
    if args[i] == "-S":
        i += 2
    elif args[i].startswith("--autostart"):
        i += 1
    else:
        break
cmd = args[i:]

if cmd[:2] == ["session", "ls"]:
    print(json.dumps({{"sessions": [{{"session_id": "session:existing-df", "label": "Dark Factory"}}]}}))
    raise SystemExit(0)
if cmd[:2] == ["session", "new"]:
    raise SystemExit("session new must not be called when session already exists")
if cmd[:1] == ["run"]:
    sep = cmd.index("--")
    subprocess.Popen(
        cmd[sep + 1:],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print(json.dumps({{"block": {{"id": "blk_reuse"}}}}))
    raise SystemExit(0)
print(json.dumps({{"id": "blk_reuse"}}))
raise SystemExit(0)
"""
    )
    os.chmod(script, stat.S_IRWXU)

    backend = RexBackend(binary=str(script), session="Dark Factory", autostart=True)
    code, stdout, _ = backend.supervise(
        [sys.executable, "-c", "print('ok')"],
        b"",
        10.0,
        tmp_path,
        dict(os.environ),
        max_output_bytes=10_000,
        runtime_dir=tmp_path,
        label="test-reuse",
    )
    assert code == 0 and stdout.strip() == b"ok"
    calls = [json.loads(line)["argv"] for line in log.read_text().splitlines()]
    assert not any("new" in argv and "session" in argv for argv in calls)
    run_calls = [argv for argv in calls if "run" in argv]
    assert run_calls and "session:existing-df" in run_calls[0]
