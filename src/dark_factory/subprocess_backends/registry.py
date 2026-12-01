"""Registry and health inspection for switchable subprocess backends."""

from __future__ import annotations

from typing import Any

from dark_factory.subprocess_backends.base import (
    BACKEND_NAMES,
    DEFAULT_SUBPROCESS_CONFIG,
    SubprocessBackend,
)
from dark_factory.subprocess_backends.direct import DirectBackend
from dark_factory.subprocess_backends.herdr import HerdrBackend
from dark_factory.subprocess_backends.rex import RexBackend


def normalized_subprocess_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Merge user config with defaults into a complete subprocess config dict."""
    raw = raw or {}
    herdr = {**DEFAULT_SUBPROCESS_CONFIG["herdr"], **(raw.get("herdr") or {})}
    rex = {**DEFAULT_SUBPROCESS_CONFIG["rex"], **(raw.get("rex") or {})}
    return {
        "backend": str(raw.get("backend") or DEFAULT_SUBPROCESS_CONFIG["backend"]),
        "scope": str(raw.get("scope") or DEFAULT_SUBPROCESS_CONFIG["scope"]),
        "keep_open": bool(raw.get("keep_open", DEFAULT_SUBPROCESS_CONFIG["keep_open"])),
        "herdr": herdr,
        "rex": rex,
    }


def backend_for(
    subprocess_cfg: dict[str, Any] | None = None,
    override: str | None = None,
) -> SubprocessBackend:
    """Instantiate the selected subprocess backend from operator config."""
    cfg = normalized_subprocess_config(subprocess_cfg)
    name = override or cfg["backend"]
    if name not in BACKEND_NAMES:
        raise ValueError(f"unsupported subprocess backend {name!r}")
    if name == "direct":
        return DirectBackend()
    if name == "herdr":
        h = cfg["herdr"]
        return HerdrBackend(
            binary=h["binary"],
            session=h["session"],
            workspace=h["workspace"],
            machine=h["machine"],
            keep_open=cfg["keep_open"],
        )
    r = cfg["rex"]
    return RexBackend(
        binary=r["binary"],
        session=r["session"],
        server=r["server"],
        window=r["window"],
        autostart=bool(r["autostart"]),
        keep_open=cfg["keep_open"],
    )


def all_backend_health(
    subprocess_cfg: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Inspect availability and server reachability for direct, herdr, and rex."""
    cfg = normalized_subprocess_config(subprocess_cfg)
    return {
        name: backend_for(cfg, override=name).check_health()
        for name in ("direct", "herdr", "rex")
    }
