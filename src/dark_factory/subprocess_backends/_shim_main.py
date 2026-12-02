"""Clean module entrypoint for supervised multiplexer panes (avoids runpy warning)."""

from __future__ import annotations

from dark_factory.subprocess_backends.shim import main

if __name__ == "__main__":
    raise SystemExit(main())
