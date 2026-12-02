"""Read a credential from the environment or from a mounted secret file.

``NAME`` holds the value directly. ``NAME_FILE`` names a file that holds it,
which is how container secrets are delivered: the value never sits in the
process environment of the service that mounts it.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Mapping

MAX_SECRET_BYTES = 64 * 1024


def _extract_json_path(raw: str, dotted: str) -> str:
    data = json.loads(raw)
    cur: object = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return ""
        cur = cur[part]
    return cur.strip() if isinstance(cur, str) else ""


def secret(name: str, environ: Mapping[str, str] | None = None) -> str:
    """The credential's value, or an empty string when it is not provided."""
    environ = os.environ if environ is None else environ
    if not name:
        return ""
    path = environ.get(name + "_FILE", "")
    if path:
        if not os.path.isabs(path):
            raise ValueError(f"{name}_FILE must be an absolute path")
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SECRET_BYTES:
            raise ValueError(f"{name}_FILE must be a small regular file")
        with open(path, encoding="utf-8") as stream:
            raw = stream.read().rstrip("\r\n")
        json_path = environ.get(name + "_JSON_PATH", "").strip()
        if json_path:
            try:
                return _extract_json_path(raw, json_path)
            except (ValueError, TypeError):
                return ""
        return raw
    alias = environ.get(name + "_ENV", "").strip()
    if alias and alias != name:
        val = environ.get(alias, "")
        if val:
            return val
    return environ.get(name, "")
