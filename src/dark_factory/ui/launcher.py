"""Open the operator UI in a browser or terminal multiplexer."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import webbrowser
from typing import Any

from dark_factory.subprocess_backends.herdr import HerdrBackend, _extract_id
from dark_factory.subprocess_backends.registry import backend_for
from dark_factory.subprocess_backends.rex import RexBackend, _extract_block_id


def _herdr_id(output: str, keys: tuple[str, ...]) -> str:
    """Extract an ID from either a single Herdr record or a list response."""
    try:
        value = json.loads(output)
    except ValueError:
        return _extract_id(output, keys)

    def find(item: Any) -> str:
        if isinstance(item, dict):
            for key in keys:
                candidate = item.get(key)
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
            for candidate in item.values():
                found = find(candidate)
                if found:
                    return found
        elif isinstance(item, list):
            for candidate in item:
                found = find(candidate)
                if found:
                    return found
        return ""

    return find(value)


def _api_url(cfg: Any) -> str:
    host = cfg.api_host
    if host in {"", "0.0.0.0"}:
        host = "127.0.0.1"
    elif host == "::":
        host = "[::1]"
    return f"http://{host}:{cfg.api_port}"


def _tui_argv(cfg: Any, api_url: str, work_item_id: str | None) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        "dark_factory",
        "--config",
        str(cfg.source_path),
        "--api-url",
        api_url,
        "tui",
    ]
    if work_item_id:
        argv.append(work_item_id)
    return argv


def _label(work_item_id: str | None) -> str:
    return f"dark-factory-tui-{work_item_id}" if work_item_id else "dark-factory-tui"


def _open_rex(cfg: Any, argv: list[str], work_item_id: str | None) -> dict[str, Any]:
    backend = backend_for(cfg.subprocess, override="rex")
    assert isinstance(backend, RexBackend)
    try:
        session = backend._ensure_session()
        args = ["run", "--shell=none", "--focus=true", "--json"]
        if session:
            args += ["-s", session]
        if backend.window:
            args += ["-w", backend.window]
        args += ["--label", _label(work_item_id), "--", *argv]
        proc = backend._run(args)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"rex failed to open TUI: {exc}") from exc
    block_id = _extract_block_id(proc.stdout or "") if proc.returncode == 0 else ""
    if not block_id:
        detail = (proc.stderr or proc.stdout or "no block ID returned").strip()[:500]
        raise RuntimeError(f"rex failed to open TUI: {detail}")
    return {
        "opened": True,
        "mode": "tui",
        "backend": "rex",
        "target_id": block_id,
        "session": session,
        "work_item_id": work_item_id,
    }


def _open_herdr(cfg: Any, argv: list[str], work_item_id: str | None) -> dict[str, Any]:
    backend = backend_for(cfg.subprocess, override="herdr")
    assert isinstance(backend, HerdrBackend)
    label = _label(work_item_id)
    try:
        created = backend._run(["workspace", "create", "--focus", "--label", label])
        if created.returncode != 0:
            detail = created.stderr or created.stdout or "workspace create failed"
            raise RuntimeError(detail.strip())
        pane_id = _herdr_id(created.stdout or "", ("pane_id", "active_pane_id"))
        if not pane_id:
            workspace_id = _herdr_id(created.stdout or "", ("workspace_id", "id"))
            if not workspace_id:
                raise RuntimeError("herdr returned no workspace ID")
            panes = backend._run(["pane", "list", "--workspace", workspace_id])
            if panes.returncode != 0:
                detail = panes.stderr or panes.stdout or "pane list failed"
                raise RuntimeError(detail.strip())
            pane_id = _herdr_id(panes.stdout or "", ("pane_id", "id"))
        if not pane_id:
            raise RuntimeError("herdr returned no pane ID")
        run = backend._run(["pane", "run", pane_id, *argv])
        if run.returncode != 0:
            raise RuntimeError((run.stderr or run.stdout or "pane run failed").strip())
        renamed = backend._run(["pane", "rename", pane_id, label])
        if renamed.returncode != 0:
            detail = renamed.stderr or renamed.stdout or "pane rename failed"
            raise RuntimeError(detail.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"herdr failed to open TUI: {exc}") from exc
    return {
        "opened": True,
        "mode": "tui",
        "backend": "herdr",
        "target_id": pane_id,
        "session": backend.session,
        "work_item_id": work_item_id,
    }


def _open_browser(url: str) -> str:
    launcher = "open" if sys.platform == "darwin" else "xdg-open"
    executable = shutil.which(launcher)
    if executable:
        subprocess.Popen(
            [executable, url],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return launcher
    webbrowser.open_new_tab(url)
    return "webbrowser"


def open_ui(
    cfg: Any,
    *,
    mode: str = "tui",
    work_item_id: str | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    if mode not in {"tui", "gui"}:
        raise ValueError("mode must be 'tui' or 'gui'")
    if backend not in {None, "", "rex", "herdr", "direct"}:
        raise ValueError("backend must be 'rex', 'herdr', or 'direct'")
    api_url = _api_url(cfg)
    if mode == "gui":
        url = f"{api_url}/"
        if work_item_id:
            url += f"#item={work_item_id}"
        launcher = _open_browser(url)
        return {
            "opened": True,
            "mode": "gui",
            "url": url,
            "launcher": launcher,
            "work_item_id": work_item_id,
        }
    argv = _tui_argv(cfg, api_url, work_item_id)
    effective_backend = backend or cfg.subprocess["backend"]
    if effective_backend == "rex":
        return _open_rex(cfg, argv, work_item_id)
    if effective_backend == "herdr":
        return _open_herdr(cfg, argv, work_item_id)
    return {
        "opened": False,
        "mode": "tui",
        "backend": "direct",
        "reason": "direct backend has no terminal multiplexer",
        "command": argv,
        "work_item_id": work_item_id,
    }
