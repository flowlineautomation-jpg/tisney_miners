"""The owner's error registry (version 1.0), as far as an agent is concerned.

Only the codes the registry says an AGENT reports are here. ``1030`` (the validator's finding about a book), ``4030``/``4040`` (the
judging gates) and the upload and screening codes are never an agent's to send: the platform ignores a claim of a fault that is not the
agent's to claim. A code is a number and never changes; the name is a label.

The registry is still a draft (OD-24). If a number changes, change it here and in ``tests/reference_agent/test_errors.py``.
"""

from __future__ import annotations

from enum import IntEnum
from typing import Any

from src import config
from src.logs import redact


class Code(IntEnum):
    INVALID_TASK = 1010  # a malformed task: a required field is missing, a value has the wrong type
    UNSUPPORTED_SCHEMA = 1020  # a protocol or book schema version this agent does not speak
    ASSET_UNAVAILABLE = 1040  # a reference file could not be fetched
    PACKAGING_FAILED = 1050  # the finished pictures could not be delivered, or came back different from what was sent
    PROXY_AUTH_FAILED = 2010  # a token is missing, malformed, rejected or expired
    PROVIDER_UNAVAILABLE = 2020  # the model provider (through the gateway) is down or does not answer
    INVALID_PROXY_URL_SETTING = 2030  # a URL setting is missing or malformed
    PROVIDER_RATE_LIMIT = 2040  # the provider is limiting the calls
    BUDGET_EXCEEDED = 3010  # the generation budget is used up (or would be by the next call)
    DEADLINE_EXCEEDED = 3020  # the time is used up
    GENERATION_FAILED = 4010  # generation failed in a way the other codes do not describe
    QUALITY_REPAIR_EXHAUSTED = 4020  # a page was still unusable after every repair the task allows
    INTERNAL_AGENT_ERROR = 9010  # anything unexpected inside this agent


#: ``retryable`` as the registry gives it (the platform decides what to do; this is only what the agent says)
RETRYABLE = frozenset({Code.ASSET_UNAVAILABLE, Code.PROVIDER_UNAVAILABLE, Code.PROVIDER_RATE_LIMIT})

#: the HTTP status the answer is sent with. The validator reads the typed error, not the status; the status is for a human with curl.
HTTP_STATUS = {
    Code.INVALID_TASK: 400,
    Code.UNSUPPORTED_SCHEMA: 400,
    Code.ASSET_UNAVAILABLE: 502,
    Code.PACKAGING_FAILED: 502,
    Code.PROXY_AUTH_FAILED: 502,
    Code.PROVIDER_UNAVAILABLE: 502,
    Code.INVALID_PROXY_URL_SETTING: 500,
    Code.PROVIDER_RATE_LIMIT: 503,
    Code.BUDGET_EXCEEDED: 402,
    Code.DEADLINE_EXCEEDED: 504,
    Code.GENERATION_FAILED: 500,
    Code.QUALITY_REPAIR_EXHAUSTED: 500,
    Code.INTERNAL_AGENT_ERROR: 500,
}

_MAX_TEXT = 300
_MAX_DETAIL_ITEMS = 12


def _clip(value: Any, depth: int = 0) -> Any:
    """A detail value that is small, JSON and free of surprises: text is cut, containers are bounded, anything odd becomes text."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        value = redact(value)
        return value if len(value) <= _MAX_TEXT else value[:_MAX_TEXT] + "…"
    if depth < 2 and isinstance(value, (list, tuple)):
        return [_clip(item, depth + 1) for item in list(value)[:_MAX_DETAIL_ITEMS]]
    if depth < 2 and isinstance(value, dict):
        return {str(k)[:64]: _clip(v, depth + 1) for k, v in list(value.items())[:_MAX_DETAIL_ITEMS]}
    return _clip(str(value), depth + 1)


class AgentFailure(Exception):
    """A typed failure: it becomes ``{"status": "failed", "error": {...}}`` with the registry's number, never a stack trace."""

    def __init__(self, code: Code, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = redact(
            message
        )  # a message is often built from what a service answered: nothing secret leaves in it
        self.detail = {k: _clip(v) for k, v in detail.items() if v is not None}

    def error(self) -> dict[str, Any]:
        error: dict[str, Any] = {
            "code": int(self.code),
            "name": self.code.name,
            "message": self.message[: _MAX_TEXT * 2],
            "retryable": self.code in RETRYABLE,
        }
        if self.detail:
            error["detail"] = self.detail
        return error

    def body(self, task_id: str | None) -> dict[str, Any]:
        return {
            "protocol_version": config.PROTOCOL_VERSION,
            "task_id": task_id,
            "status": "failed",
            "error": self.error(),
        }

    @property
    def http_status(self) -> int:
        return HTTP_STATUS[self.code]
