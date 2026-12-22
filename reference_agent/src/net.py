"""One small HTTP client for the two services the agent talks to (the gateway and the artifact store), on the standard library.

What it does on purpose: no redirect is followed (a token must never be sent to a place the platform did not name), the proxy settings of
the environment are not used, only ``http`` and ``https`` are spoken, an answer is read with a limit on bytes AND on time, and a
compressed answer is refused (so a few kilobytes cannot become a few hundred megabytes). An HTTP error status is an ordinary answer, not
an exception: the caller decides what 429 or 503 means. Only a failure to get an answer at all is a :class:`NetworkError`.
"""

from __future__ import annotations

import http.client
import socket
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit


class NetworkError(Exception):
    """No answer: ``kind`` is ``timeout``, ``connect``, ``protocol`` or ``too_large``. The text never holds an address or a header."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]  # lower-case names
    body: bytes

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def check_url(url: str) -> str:
    """The URL, if it is one this client will speak to (``http(s)://host[:port][/path]``, no credentials, no fragment); else ``ValueError``."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
    ):
        raise ValueError("not an http(s) URL without credentials")
    try:
        parts.port  # noqa: B018 (raises ValueError for a port that is not a number)
    except ValueError as error:
        raise ValueError("the port is not a number") from error
    return url


def _arm(connection: http.client.HTTPConnection, deadline: float, clock: Callable[[], float]) -> None:
    """Give the socket what is left of the call's time, so that no single step can outlast the whole."""
    remaining = deadline - clock()
    if remaining <= 0:
        raise NetworkError("timeout")
    if connection.sock is not None:
        connection.sock.settimeout(remaining)


def request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 30.0,
    max_response_bytes: int = 1_000_000,
    clock: Callable[[], float] = time.monotonic,
) -> Response:
    """One request, one answer. ``timeout`` bounds the whole call: connecting, sending, and reading every byte of the answer."""
    parts = urlsplit(check_url(url))
    deadline = clock() + timeout
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    sent = {"Accept-Encoding": "identity", "Connection": "close", **(headers or {})}
    connection: http.client.HTTPConnection
    if parts.scheme == "https":
        connection = http.client.HTTPSConnection(
            parts.hostname or "", parts.port, timeout=timeout, context=ssl.create_default_context()
        )
    else:
        connection = http.client.HTTPConnection(parts.hostname or "", parts.port, timeout=timeout)
    try:
        try:
            connection.connect()
            _arm(connection, deadline, clock)
            connection.request(method, target, body=body, headers=sent)
            _arm(connection, deadline, clock)
            answer = connection.getresponse()
            encoding = (answer.getheader("Content-Encoding") or "identity").strip().lower()
            if encoding not in ("", "identity"):
                raise NetworkError("protocol")
            chunks: list[bytes] = []
            total = 0
            while True:
                _arm(connection, deadline, clock)
                chunk = answer.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_response_bytes:
                    raise NetworkError("too_large")
                chunks.append(chunk)
            return Response(answer.status, {k.lower(): v for k, v in answer.getheaders()}, b"".join(chunks))
        except (TimeoutError, socket.timeout) as error:
            raise NetworkError("timeout") from error
        except (
            OSError,
            http.client.HTTPException,
        ) as error:  # refused, reset, DNS, TLS, IncompleteRead, a status line that is not HTTP
            raise NetworkError("connect") from error
    finally:
        connection.close()
