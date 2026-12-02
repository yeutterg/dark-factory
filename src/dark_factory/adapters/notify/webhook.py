"""Small webhook adapter for Slack, Discord, ntfy, or generic JSON endpoints."""

from __future__ import annotations

import argparse
import json
import sys
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from dark_factory.contracts import CONTRACT_VERSION, ContractError, validate_request
from dark_factory.secrets import secret


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ContractError("notification webhooks cannot redirect")


def _message(item: dict) -> str:
    reason = f" — {item['reason']}" if item.get("reason") else ""
    return (
        f"[{item['event']}] {item['title']} · {item['stage']}{reason}\n"
        f"{item['deep_link']}"
    )


def handle(request: dict, url: str, kind: str, timeout: float = 10.0) -> dict:
    validate_request(request)
    if request["operation"] != "notify":
        raise ContractError("unsupported notification operation")
    item = request["input"]
    required = {
        "event",
        "repo",
        "entity_kind",
        "entity_id",
        "title",
        "stage",
        "reason",
        "deep_link",
    }
    if set(item) != required or not all(isinstance(item[key], str) for key in required):
        raise ContractError("invalid notification payload")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ContractError("notification URL must be HTTP(S)")
    if parsed.scheme != "https" and parsed.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
    }:
        raise ContractError("remote notification URL must use HTTPS")
    message = _message(item)
    if kind == "slack":
        body = {"text": message, "request_id": request["request_id"]}
    elif kind == "discord":
        body = {"content": message, "request_id": request["request_id"]}
    elif kind == "ntfy":
        body = {
            "topic": item["repo"],
            "title": item["title"],
            "message": message,
            "request_id": request["request_id"],
        }
    else:
        body = {**item, "request_id": request["request_id"]}
    data = json.dumps(body).encode()
    response = build_opener(_NoRedirect()).open(
        Request(
            url,
            data,
            {
                "Content-Type": "application/json",
                "X-Idempotency-Key": request["request_id"],
            },
        ),
        timeout=timeout,
    )
    try:
        response.read(4097)
        if not 200 <= response.status < 300:
            raise ContractError(f"notification endpoint returned {response.status}")
    finally:
        response.close()
    return {
        "contract_version": CONTRACT_VERSION,
        "request_id": request["request_id"],
        "operation": "notify",
        "ok": True,
        "evidence": {"delivered": True, "kind": kind},
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--kind", choices=["generic", "slack", "discord", "ntfy"], default="generic"
    )
    parser.add_argument("--url-env", required=True)
    parser.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    try:
        request = json.load(sys.stdin)
        url = secret(args.url_env)
        if not url:
            raise ContractError("notification URL secret is missing")
        result = handle(request, url, args.kind, args.timeout)
    except Exception as exc:
        operation = (
            request.get("operation", "notify")
            if isinstance(locals().get("request"), dict)
            else "notify"
        )
        request_id = (
            request.get("request_id", "invalid")
            if isinstance(locals().get("request"), dict)
            else "invalid"
        )
        result = {
            "contract_version": CONTRACT_VERSION,
            "request_id": request_id,
            "operation": operation,
            "ok": False,
            "evidence": {},
            "error": str(exc)[:500],
        }
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
