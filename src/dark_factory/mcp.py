"""Dependency-free stdio MCP façade with contributor-only tools."""

from __future__ import annotations

import json
import sys

TOOLS = {
    "work_next": ("work-next", ("work_item_id",)),
    "work_routes": ("work-routes", ()),
    "work_start": (
        "work-start",
        ("repo", "number", "title", "body", "execution_mode", "local"),
    ),
    "work_plan": (
        "work-plan",
        ("work_item_id", "proposal", "execution_mode", "route_overrides"),
    ),
    "work_checkout": ("work-checkout", ("work_item_id",)),
    "work_submit": ("work-submit", ("work_item_id", "bundle")),
    "work_status": ("work-status", ("work_item_id",)),
    "work_wait": ("work-wait", ("work_item_id", "until_states", "timeout_seconds")),
    "work_review_bundle": ("work-review-bundle", ("work_item_id",)),
    "work_handoff": ("handoff", ("work_item_id",)),
    "work_feedback": ("work-feedback", ("work_item_id", "findings")),
    "ui_open": ("ui-open", ("mode", "work_item_id", "backend")),
}

DESCRIPTIONS = {
    "work_next": (
        "Start here: inspect configured repos/active work and return the exact "
        "next tool to call and what is missing (work_item_id is optional)."
    ),
    "work_routes": "List approved stage routes for this Dark Factory controller.",
    "work_start": (
        "Start (or find) a work item for a target-repo issue. Pass only "
        "target-repo-scoped issue text (never external orchestrator notes)."
    ),
    "work_plan": (
        "Submit a plan draft or ask the factory planner to draft one for work_item_id."
    ),
    "work_checkout": "Get a factory-owned worktree for an approved external-mode work item.",
    "work_submit": "Submit worktree changes as an immutable candidate for verification.",
    "work_status": "Show current work item stage, blockers, and next_step guidance.",
    "work_wait": "Wait (up to 20s per call) for a work item to reach a target state.",
    "work_review_bundle": "Fetch the commit-bound diff and verification bundle for review.",
    "work_handoff": "Export the approved plan as a clean Markdown handoff prompt for another trusted agent.",
    "work_feedback": "Submit structured review findings for bounded remediation.",
    "ui_open": "Open the Dark Factory TUI or browser UI, optionally at a work item.",
}

SCHEMAS = {
    "repo": {"type": "string", "pattern": r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"},
    "number": {"type": "integer", "minimum": 1},
    "title": {"type": "string"},
    "body": {"type": "string"},
    "execution_mode": {"type": "string", "enum": ["external", "factory"]},
    "local": {"type": "boolean"},
    "work_item_id": {"type": "string", "minLength": 1},
    "proposal": {"type": "object"},
    "route_overrides": {
        "type": "object",
        "additionalProperties": {"type": "string"},
    },
    "bundle": {"type": "string"},
    "until_states": {"type": "array", "items": {"type": "string"}},
    "timeout_seconds": {"type": "number", "minimum": 0, "maximum": 20},
    "findings": {
        "type": "array",
        "minItems": 1,
        "items": {"oneOf": [{"type": "string"}, {"type": "object"}]},
    },
    "mode": {"type": "string", "enum": ["tui", "gui"]},
    "backend": {"type": "string", "enum": ["rex", "herdr", "direct"]},
}


def definitions():
    return [
        {
            "name": name,
            "description": DESCRIPTIONS.get(
                name, f"Dark Factory contributor operation {command}"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {key: SCHEMAS[key] for key in params},
                "additionalProperties": False,
            },
        }
        for name, (command, params) in TOOLS.items()
    ]


def serve(transport, actor="mcp"):
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            method = request.get("method")
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "dark-factory", "version": "1"},
                }
            elif method == "tools/list":
                result = {"tools": definitions()}
            elif method == "tools/call":
                params = request.get("params", {})
                name = params.get("name")
                if name not in TOOLS:
                    raise ValueError("unknown or unauthorized tool")
                command, allowed = TOOLS[name]
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict) or set(arguments) - set(allowed):
                    raise ValueError("invalid tool arguments")
                if command == "work-plan" and isinstance(
                    arguments.get("proposal"), dict
                ):
                    arguments = {
                        **arguments,
                        "proposal": json.dumps(arguments["proposal"]),
                    }
                value = transport.command(command, arguments, actor)
                result = {
                    "content": [{"type": "text", "text": json.dumps(value)}],
                    "structuredContent": value,
                }
            elif method == "notifications/initialized":
                continue
            else:
                raise ValueError("unsupported MCP method")
            response = {"jsonrpc": "2.0", "id": request.get("id"), "result": result}
        except Exception as exc:
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32602, "message": str(exc)[:300]},
            }
        print(json.dumps(response), flush=True)
