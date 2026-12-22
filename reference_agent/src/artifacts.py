"""The artifact store: where a finished picture goes, so that the book can name it by id.

``PUT <BOOK_ARTIFACT_UPLOAD_URL>/<asset id>`` with the run's artifact token and the file as the body. The platform measures the size and
the SHA-256 itself and answers with what it measured; a file that came back different from what was sent is not delivered, and the agent
says so (``1050``). The same id with the same bytes, role and type is idempotent, so a repeated upload after a lost answer is safe; the same
id with other bytes is refused, because a replaced asset needs a new id.

This store is the platform's own surface, so its errors are the registry's error object (not a problem document):

======================  =====================================  ============================================
the store said          the agent answers                      and does what first
======================  =====================================  ============================================
401 / 2010              2010 PROXY_AUTH_FAILED                 nothing
404                     2030 INVALID_PROXY_URL_SETTING         nothing: the URL is wrong
408, 429, 5xx / 1040    1040 ASSET_UNAVAILABLE (retryable)     waits (``Retry-After``) and repeats, 3 tries
409, 413, 422 / 1030    1050 PACKAGING_FAILED                  nothing: it is about this file
no answer at all        1040 ASSET_UNAVAILABLE (retryable)     waits and repeats, 3 tries
======================  =====================================  ============================================

The same store gives a task's reference files back: ``GET <BOOK_ARTIFACT_DOWNLOAD_URL>/<asset id>`` with the artifact token. The answer
carries the file's SHA-256 in ``X-Asset-Sha256``; checking the bytes against it is the caller's job (``src.references``). There a missing
file (404 / 1040), a busy store (408, 429, 5xx: repeated, 3 tries), a file bigger than the caller allows and a dead token are all failures to
get the input, and every one but the dead token (``2010``) ends the book as ``1040``, which the platform retries without blaming the miner.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from src import config, net
from src.errors import AgentFailure, Code
from src.limits import Limits
from src.logs import log


class ArtifactStore:
    def __init__(
        self,
        upload_url: str,
        token: str,
        limits: Limits,
        *,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[..., net.Response] = net.request,
        download_url: str | None = None,
    ) -> None:
        self._base = upload_url.rstrip("/")
        self._download_base = download_url.rstrip("/") if download_url else None
        self._token = token
        self._limits = limits
        self._clock = clock
        self._send = send

    def upload(
        self, asset_id: str, data: bytes, *, mime: str, role: str, request_id: str | None = None
    ) -> dict[str, Any]:
        """Deliver one file. Returns what the platform measured: ``{"asset_id", "role", "size_bytes", "sha256"}``."""
        sha256 = hashlib.sha256(data).hexdigest()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": mime,
            "X-Asset-Role": role,
            "X-Asset-Sha256": sha256,
            **({"X-Gateway-Request-Id": request_id} if request_id else {}),
        }
        url = f"{self._base}/{quote(asset_id, safe=':')}"
        facts: dict[str, Any] = {"operation": "upload", "asset_id": asset_id}
        for attempt in range(1, config.TRANSIENT_ATTEMPTS + 1):
            self._limits.check_time("an upload", asset_id=asset_id)
            started = self._clock()
            try:
                response = self._send(
                    "PUT",
                    url,
                    headers=headers,
                    body=data,
                    timeout=self._limits.call_timeout(config.UPLOAD_TIMEOUT_SECONDS),
                    max_response_bytes=config.MAX_UPLOAD_ANSWER_BYTES,
                )
            except net.NetworkError as error:
                failure = AgentFailure(
                    Code.ASSET_UNAVAILABLE,
                    f"The artifact store did not answer ({error.kind}).",
                    attempt=attempt,
                    **facts,
                )
                log("artifact.no_answer", level="warning", asset_id=asset_id, kind=error.kind, attempt=attempt)
                if attempt == config.TRANSIENT_ATTEMPTS:
                    raise failure from None
                self._limits.pause(config.BACKOFF_SECONDS * 2 ** (attempt - 1))
                continue
            log(
                "artifact.upload",
                asset_id=asset_id,
                status=response.status,
                bytes=len(data),
                seconds=round(self._clock() - started, 2),
                attempt=attempt,
            )
            if response.status in (200, 201):
                return self._checked(response, asset_id, len(data), sha256)
            failure, wait = self._classify(response, attempt, facts)
            if wait is None or attempt == config.TRANSIENT_ATTEMPTS:
                raise failure
            self._limits.pause(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _checked(response: net.Response, asset_id: str, size: int, sha256: str) -> dict[str, Any]:
        try:
            measured = json.loads(response.body)
        except ValueError:
            measured = None
        if (
            not isinstance(measured, dict)
            or measured.get("sha256") != sha256
            or measured.get("size_bytes") != size
            or measured.get("asset_id") != asset_id
        ):
            raise AgentFailure(
                Code.PACKAGING_FAILED,
                "The artifact store measured a different file from the one sent.",
                operation="upload",
                asset_id=asset_id,
                sent_bytes=size,
                measured=measured if isinstance(measured, dict) else None,
            )
        return measured

    @staticmethod
    def _classify(response: net.Response, attempt: int, facts: dict[str, Any]) -> tuple[AgentFailure, float | None]:
        try:
            parsed = json.loads(response.body[:65536])
        except ValueError:
            parsed = None
        error = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
        code = error.get("code") if isinstance(error.get("code"), int) else None
        message = error.get("message") if isinstance(error.get("message"), str) else ""
        status = response.status
        context = {"http_status": status, "store_code": code, "attempt": attempt, **facts}
        retry_after = response.header("retry-after")
        wait = (
            float(retry_after)
            if retry_after and retry_after.strip().isdigit()
            else config.BACKOFF_SECONDS * 2 ** (attempt - 1)
        )

        if status == 401 or code == 2010:
            return AgentFailure(Code.PROXY_AUTH_FAILED, "The artifact store rejected the run's token.", **context), None
        if status == 404:
            return AgentFailure(
                Code.INVALID_PROXY_URL_SETTING,
                "The artifact store has no such route: check BOOK_ARTIFACT_UPLOAD_URL.",
                **context,
            ), None
        if status in (408, 429) or status >= 500:
            return AgentFailure(
                Code.ASSET_UNAVAILABLE, "The artifact store could not take the file now.", **context
            ), wait
        return AgentFailure(
            Code.PACKAGING_FAILED,
            f"The artifact store refused the file ({message or 'HTTP ' + str(status)}).",
            **context,
        ), None

    # -------------------------------------------------------------------------------------- inputs
    def fetch(self, asset_id: str, *, max_bytes: int) -> tuple[bytes, dict[str, str]]:
        """One reference file of the task: ``(its bytes, the answer's headers in lower case)``, or a typed ``1040`` (``2010`` if the token
        is dead). The file is not looked into here: whether it is the right size, type and hash is for the caller."""
        if self._download_base is None:
            raise AgentFailure(
                Code.INVALID_PROXY_URL_SETTING,
                "BOOK_ARTIFACT_DOWNLOAD_URL is missing: the task has reference files and nowhere to read them from.",
                setting="BOOK_ARTIFACT_DOWNLOAD_URL",
            )
        url = f"{self._download_base}/{quote(asset_id, safe=':')}"
        facts: dict[str, Any] = {"operation": "download", "asset_id": asset_id}
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "*/*"}
        for attempt in range(1, config.TRANSIENT_ATTEMPTS + 1):
            self._limits.check_time("a reference download", asset_id=asset_id)
            started = self._clock()
            try:
                response = self._send(
                    "GET",
                    url,
                    headers=headers,
                    timeout=self._limits.call_timeout(config.UPLOAD_TIMEOUT_SECONDS),
                    max_response_bytes=max_bytes,
                )
            except net.NetworkError as error:
                log("artifact.download_no_answer", level="warning", asset_id=asset_id, kind=error.kind, attempt=attempt)
                failure = AgentFailure(
                    Code.ASSET_UNAVAILABLE,
                    f"The reference file could not be read ({error.kind}).",
                    reason=error.kind,
                    attempt=attempt,
                    **facts,
                )
                if error.kind == "too_large" or attempt == config.TRANSIENT_ATTEMPTS:
                    raise failure from None
                self._limits.pause(config.BACKOFF_SECONDS * 2 ** (attempt - 1))
                continue
            log(
                "artifact.download",
                asset_id=asset_id,
                status=response.status,
                bytes=len(response.body),
                seconds=round(self._clock() - started, 2),
                attempt=attempt,
            )
            if response.status == 200:
                return response.body, dict(response.headers)
            failure, wait = self._classify_download(response, attempt, facts)
            if wait is None or attempt == config.TRANSIENT_ATTEMPTS:
                raise failure
            self._limits.pause(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _classify_download(
        response: net.Response, attempt: int, facts: dict[str, Any]
    ) -> tuple[AgentFailure, float | None]:
        status = response.status
        context = {"http_status": status, "attempt": attempt, **facts}
        retry_after = response.header("retry-after")
        wait = (
            float(retry_after)
            if retry_after and retry_after.strip().isdigit()
            else config.BACKOFF_SECONDS * 2 ** (attempt - 1)
        )
        if status == 401:
            return AgentFailure(Code.PROXY_AUTH_FAILED, "The artifact store rejected the run's token.", **context), None
        if status in (408, 429) or status >= 500:
            return AgentFailure(
                Code.ASSET_UNAVAILABLE,
                "The artifact store could not give the reference file now.",
                reason="busy",
                **context,
            ), wait
        reason = "not_found" if status == 404 else "refused"
        return AgentFailure(
            Code.ASSET_UNAVAILABLE, f"The reference file could not be read ({reason}).", reason=reason, **context
        ), None
