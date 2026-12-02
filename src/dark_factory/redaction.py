"""One redaction pass for text that leaves a harness: stderr, errors, output, events.

Exact credential values are replaced first; then common credential shapes and
credential values with meaningful prefixes, so a token the worker was never
given (one the agent found) is still masked without obscuring useful context.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MIN_SECRET_LENGTH = 8
SHAPES = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|(?:AIza[A-Za-z0-9_-]{30,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    r"|sk-or-v1-[A-Za-z0-9]{20,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{30,}"
    r"|AKIA[A-Z0-9]{16}|tgp_v1_[A-Za-z0-9_-]{20,})"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
)
BEARER = re.compile(
    r"(Authorization:\s*Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE
)
QUERY_SECRET = re.compile(
    r"([?&](?:api_key|access_token|token|key)=)[^&#\s'\"]+", re.IGNORECASE
)
MASK = "[REDACTED]"


def redact(text: str | None, secrets: Iterable[str] = ()) -> str:
    """The text with known credential values and credential-shaped strings masked."""
    if not text:
        return text or ""
    for value in sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= MIN_SECRET_LENGTH},
        key=len,
        reverse=True,
    ):
        text = text.replace(value, MASK)
    text = SHAPES.sub(MASK, text)
    text = BEARER.sub(lambda match: match.group(1) + MASK, text)
    return QUERY_SECRET.sub(lambda match: match.group(1) + MASK, text)
