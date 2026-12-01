"""Switchable subprocess execution backends (direct, Herdr, Rex server)."""

from dark_factory.subprocess_backends.base import (
    AGENT_STATUS_STATES,
    BACKEND_NAMES,
    DEFAULT_SUBPROCESS_CONFIG,
    SCOPE_NAMES,
    AgentStatus,
    BackendHandle,
    SubprocessBackend,
)
from dark_factory.subprocess_backends.direct import DirectBackend
from dark_factory.subprocess_backends.herdr import HerdrBackend
from dark_factory.subprocess_backends.registry import (
    all_backend_health,
    backend_for,
    normalized_subprocess_config,
)
from dark_factory.subprocess_backends.rex import RexBackend

__all__ = [
    "AGENT_STATUS_STATES",
    "BACKEND_NAMES",
    "DEFAULT_SUBPROCESS_CONFIG",
    "SCOPE_NAMES",
    "AgentStatus",
    "BackendHandle",
    "DirectBackend",
    "HerdrBackend",
    "RexBackend",
    "SubprocessBackend",
    "all_backend_health",
    "backend_for",
    "normalized_subprocess_config",
]
