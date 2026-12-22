"""Logs and redaction: one JSON object per line on stderr, and nothing secret in it, in an error body or in a book.

The agent holds two secrets, the proxy token and the artifact token. Both are registered as soon as they are read, and every piece of text
that leaves this process (a log line, a typed error, a message copied from a provider's answer) passes through :func:`redact`, which also
removes anything that has the shape of a token or a provider key. Task text is data and is never logged.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from typing import Any

REDACTED = "[redacted]"
#: tokens the platform issues (``tkp_``, ``tka_``, ``tks_``), provider keys, and anything sent as a bearer credential
_PATTERNS = (
    re.compile(r"tk[pas]_[A-Za-z0-9_\-]{6,}"),
    re.compile(r"sk-or-v1-[A-Za-z0-9]{8,}"),
    re.compile(r"\b(?:sk|cpk)[-_][A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{12,}"),
)
_lock = threading.Lock()
_secrets: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a secret value, so that it is removed wherever it appears (in any text, in any case of quoting)."""
    if value and len(value) >= 8:
        with _lock:
            _secrets.add(value)


def forget_secrets() -> None:
    with _lock:
        _secrets.clear()


def secrets_in(text: str) -> list[str]:
    """Which registered secrets (never their values: the first and last characters only) appear in ``text``."""
    with _lock:
        known = list(_secrets)
    return [f"{value[:4]}…{value[-2:]}" for value in known if value in text]


def redact(text: str) -> str:
    with _lock:
        known = sorted(_secrets, key=len, reverse=True)
    for value in known:
        text = text.replace(value, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def log(event: str, level: str = "info", **fields: Any) -> None:
    """One line: ``{"ts", "level", "event", ...}``. Values are short facts (an id, a status, a number), never task text."""
    record = {"ts": round(time.time(), 3), "level": level, "event": event, **fields}
    try:
        line = json.dumps(record, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        line = json.dumps({"ts": record["ts"], "level": level, "event": event, "note": "unserializable fields"})
    print(redact(line), file=sys.stderr, flush=True)
