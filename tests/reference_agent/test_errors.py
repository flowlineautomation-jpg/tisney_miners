"""The error numbers an agent may send are the owner's registry, nothing else (registry 1.0, ``reported_by: agent``)."""

from __future__ import annotations

import json

from src.errors import RETRYABLE, AgentFailure, Code
from src.logs import register_secret

#: copied from the owner's ``error_codes_v1.json`` (the entries whose ``reported_by`` is ``agent``): number -> (name, retryable)
OWNER_AGENT_CODES = {
    1010: ("INVALID_TASK", False),
    1020: ("UNSUPPORTED_SCHEMA", False),
    1040: ("ASSET_UNAVAILABLE", True),
    1050: ("PACKAGING_FAILED", False),
    2010: ("PROXY_AUTH_FAILED", False),
    2020: ("PROVIDER_UNAVAILABLE", True),
    2030: ("INVALID_PROXY_URL_SETTING", False),
    2040: ("PROVIDER_RATE_LIMIT", True),
    3010: ("BUDGET_EXCEEDED", False),
    3020: ("DEADLINE_EXCEEDED", False),
    4010: ("GENERATION_FAILED", False),
    4020: ("QUALITY_REPAIR_EXHAUSTED", False),
    9010: ("INTERNAL_AGENT_ERROR", False),
}


def test_the_numbers_and_names_are_the_owners() -> None:
    assert {int(code): (code.name, code in RETRYABLE) for code in Code} == OWNER_AGENT_CODES


def test_the_agent_never_claims_a_finding_that_is_the_validators() -> None:
    # 1030 is the validator's finding about a book, 4030 / 4040 are the judging gates, 6010 an evaluation hold, 7xxx screening
    assert not {1030, 4030, 4040, 6010, 7010, 7020, 7030} & {int(code) for code in Code}


def test_a_failure_is_the_body_the_validator_reads() -> None:
    body = AgentFailure(Code.BUDGET_EXCEEDED, "Out of money.", spent_usd="0.09", nothing=None).body("WC-01")

    assert body == {
        "protocol_version": "1.0",
        "task_id": "WC-01",
        "status": "failed",
        "error": {
            "code": 3010,
            "name": "BUDGET_EXCEEDED",
            "message": "Out of money.",
            "retryable": False,
            "detail": {"spent_usd": "0.09"},
        },
    }


def test_a_retryable_failure_says_so() -> None:
    assert AgentFailure(Code.PROVIDER_UNAVAILABLE, "down").error()["retryable"] is True


def test_the_http_status_follows_the_kind_of_failure() -> None:
    assert AgentFailure(Code.INVALID_TASK, "x").http_status == 400
    assert AgentFailure(Code.BUDGET_EXCEEDED, "x").http_status == 402
    assert AgentFailure(Code.INTERNAL_AGENT_ERROR, "x").http_status == 500


def test_nothing_secret_leaves_in_a_message_or_a_detail() -> None:
    register_secret("tkp_0123456789abcdef")
    failure = AgentFailure(
        Code.PROXY_AUTH_FAILED,
        "rejected tkp_0123456789abcdef; header was Bearer abcdefghijklmnopqrstuv; key sk-or-v1-0123456789abcdef0123456789abcdef",
        echoed="tkp_0123456789abcdef",
    )

    text = json.dumps(failure.body("t"))

    assert "0123456789abcdef" not in text and "abcdefghijklmnopqrstuv" not in text
    assert "[redacted]" in text


def test_a_detail_is_small_and_json() -> None:
    failure = AgentFailure(Code.GENERATION_FAILED, "x", long="y" * 5000, many=list(range(100)), odd=object())

    detail = failure.error()["detail"]

    assert len(detail["long"]) <= 301 and len(detail["many"]) == 12 and isinstance(detail["odd"], str)
    json.dumps(failure.body("t"))
