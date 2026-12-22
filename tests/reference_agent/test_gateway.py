"""The gateway client against every shape of answer a provider gives, and the gateway's own refusals, without any platform."""

from __future__ import annotations

import base64
import json
import threading
import time
from decimal import Decimal
from typing import Any

import pytest
from src import config, net
from src.errors import AgentFailure, Code
from src.gateway import Answer, Gateway, UnusableAnswer, picture_part
from src.limits import Limits

from tests.reference_agent.helpers import png
from tools.virtual_platform import operation_of

DATA = png(32, "g")
URL = "data:image/png;base64," + base64.b64encode(DATA).decode()


def answer(message: dict[str, Any], **choice: Any) -> Answer:
    return Answer({"choices": [{"index": 0, "message": message, **choice}]}, "7")


# ---------------------------------------------------------------------------------------------- text
@pytest.mark.parametrize(
    "content",
    [
        "plain",
        [{"type": "text", "text": "pl"}, {"type": "text", "text": "ain"}],
        [{"text": "plain"}],  # a part without a type
        [{"type": "output_text", "text": "plain"}, {"type": "image_url", "image_url": {"url": URL}}],
        {"type": "text", "text": "plain"},
    ],
)
def test_text_comes_out_of_every_shape_of_content(content: Any) -> None:
    assert answer({"role": "assistant", "content": content}).text() == "plain"


@pytest.mark.parametrize("content", [None, "", "   \n", [], [{"type": "image_url"}], 7, [{"type": "text", "text": 5}]])
def test_an_answer_with_no_text_says_so(content: Any) -> None:
    with pytest.raises(UnusableAnswer, match="no text"):
        answer({"role": "assistant", "content": content}).text()


def test_a_refusal_is_said_as_a_refusal_and_cut_short() -> None:
    declined = answer({"role": "assistant", "content": "", "refusal": "I can't help with that. " * 50})

    with pytest.raises(UnusableAnswer, match="declined"):
        declined.text()
    assert 0 < len(declined.refusal()) <= 200


def test_a_safety_stop_without_a_text_is_a_refusal_too() -> None:
    stopped = answer({"role": "assistant", "content": None}, finish_reason="content_filter")

    assert "safety filter" in stopped.refusal()
    with pytest.raises(UnusableAnswer, match="declined"):
        stopped.text()


@pytest.mark.parametrize(
    "body",
    [{}, {"choices": []}, {"choices": [None]}, {"choices": "x"}, {"choices": [{"message": "hi"}]}, {"choices": [{}]}],
)
def test_an_answer_without_a_message_is_unusable_not_a_crash(body: dict[str, Any]) -> None:
    for read in (lambda a: a.text(), lambda a: a.image(10_000_000)):
        with pytest.raises(UnusableAnswer):
            read(Answer(body, None))
    assert Answer(body, None).finish_reason() == "" and Answer(body, None).refusal() == ""


def test_the_reason_a_model_stopped_is_read_in_lower_case() -> None:
    assert answer({"content": "x"}, finish_reason="LENGTH").finish_reason() == "length"
    assert answer({"content": "x"}, finish_reason=7).finish_reason() == ""


# ------------------------------------------------------------------------------------------- pictures
@pytest.mark.parametrize(
    "message",
    [
        {"images": [{"type": "image_url", "image_url": {"url": URL}}]},
        {"images": [{"image_url": URL}]},
        {"images": [URL]},
        {"images": [{"url": URL}]},
        {"images": [{"b64_json": base64.b64encode(DATA).decode()}]},
        {"images": [{"data": base64.b64encode(DATA).decode()}]},
        {"content": [{"type": "text", "text": "here"}, {"type": "image_url", "image_url": {"url": URL}}]},
        {"content": [{"type": "output_image", "image_url": URL}]},
        {
            "images": ["not a picture", None, 5, {"image_url": "http://example.com/x.png"}, URL]
        },  # the first good one is taken
    ],
)
def test_a_picture_is_found_wherever_a_provider_puts_it(message: dict[str, Any]) -> None:
    assert answer({"role": "assistant", **message}).image(10_000_000) == DATA


@pytest.mark.parametrize(
    "message",
    [
        {"content": "no picture here"},
        {"images": []},
        {"images": [{"image_url": {"url": "https://example.com/x.png"}}]},  # a picture is never fetched from an address
        {"images": [{"image_url": {"url": "data:image/png;base64,@@@not-base64@@@"}}]},
        {"images": [{"image_url": {"url": "data:text/plain,hello"}}]},
        {
            "images": [{"b64_json": base64.b64encode(b"this is plain text, not a picture at all").decode() * 3}]
        },  # base64 of something else
        {"images": "a string"},
        {"content": [{"type": "image_url", "image_url": {}}]},
    ],
)
def test_no_picture_is_found_where_there_is_none(message: dict[str, Any]) -> None:
    with pytest.raises(UnusableAnswer, match="no picture"):
        answer({"role": "assistant", **message}).image(10_000_000)


def test_a_picture_over_the_limit_is_not_decoded() -> None:
    big = answer({"images": [{"image_url": {"url": URL}}]})

    with pytest.raises(UnusableAnswer):
        big.image(len(DATA) // 2)


def test_a_model_that_declines_to_draw_is_said_to_have_declined() -> None:
    with pytest.raises(UnusableAnswer, match="declined: I cannot draw that"):
        answer({"role": "assistant", "content": "ok", "refusal": "I cannot draw that"}).image(10_000_000)


def test_a_picture_part_carries_the_picture_inline() -> None:
    part = picture_part("image/jpeg", b"\xff\xd8abc")

    assert part == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8abc").decode()},
    }


# --------------------------------------------------------------------------------- what is sent
class Recorder:
    """A ``send`` that records the requests and answers from a script."""

    def __init__(self, *replies: net.Response) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, *, headers: Any = None, body: bytes | None = None, **kw: Any
    ) -> net.Response:
        self.requests.append(
            {"method": method, "url": url, "headers": dict(headers or {}), "body": json.loads(body or b"{}")}
        )
        reply = self.replies.pop(0) if self.replies else ok()
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(text: str = "hello", spent: str = "0.01", remaining: str = "1.19") -> net.Response:
    body = json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}).encode()
    return net.Response(
        200,
        {"x-gateway-request-id": "5", "x-tisney-spend-usd": spent, "x-tisney-budget-remaining-usd": remaining},
        body,
    )


def refused(reserved: str, status: int = 402) -> net.Response:
    error = {
        "error": {
            "code": 3010,
            "name": "BUDGET_EXCEEDED",
            "message": "no",
            "detail": {"budget_usd": "1", "spent_usd": "0.5", "reserved_usd": reserved, "needed_usd": "0.06"},
        }
    }
    return net.Response(
        status, {"x-tisney-spend-usd": "0.5", "x-tisney-budget-remaining-usd": "0.5"}, json.dumps(error).encode()
    )


def gateway(send: Recorder, **limits: Any) -> tuple[Gateway, Limits]:
    lim = Limits(budget_usd=Decimal(1), deadline_seconds=900, sleep=lambda _: None, **limits)
    return Gateway("http://gateway.test/v1", "tkp_secret_token", lim, send=send), lim


def test_a_chat_without_a_picture_is_a_text_call_and_with_a_picture_a_looking_call() -> None:
    send = Recorder()
    gw, lim = gateway(send)

    gw.chat("m", [{"role": "user", "content": "hi"}], max_tokens=50, what="plan")
    gw.chat(
        "m",
        [{"role": "user", "content": [{"type": "text", "text": "x"}, picture_part("image/png", DATA)]}],
        max_tokens=50,
        what="look",
    )

    assert [operation_of(r["body"]) for r in send.requests] == ["TEXT_GENERATION", "REFERENCE_PROCESSING"]
    assert all(
        r["url"] == "http://gateway.test/v1/chat/completions" and r["body"]["max_tokens"] == 50 for r in send.requests
    )
    assert all(r["headers"]["Authorization"] == "Bearer tkp_secret_token" for r in send.requests)
    assert "tkp_secret_token" not in json.dumps([r["body"] for r in send.requests])


def test_a_drawing_call_asks_for_a_picture_and_names_the_most_it_may_hold() -> None:
    send = Recorder()
    gw, _ = gateway(send)

    gw.draw("img", "a fox", what="illustration", max_tokens=2048)
    gw.draw("img", "a fox", what="illustration")

    first, second = (r["body"] for r in send.requests)
    assert first["modalities"] == ["image", "text"] and first["max_tokens"] == 2048 and "max_tokens" not in second
    assert operation_of(first) == "IMAGE_GENERATION" and first["messages"] == [{"role": "user", "content": "a fox"}]


def test_a_drawing_call_with_a_reference_is_an_image_edit() -> None:
    send = Recorder()
    gw, _ = gateway(send)

    gw.draw("img", "a fox", what="illustration", references=(("image/png", DATA),))

    body = send.requests[0]["body"]
    assert operation_of(body) == "IMAGE_EDIT"
    text, picture = body["messages"][0]["content"]
    assert text == {"type": "text", "text": "a fox"} and picture["image_url"]["url"] == URL


def test_what_each_kind_of_call_costs_and_how_long_it_takes_is_learned_from_the_ledger_when_a_call_is_alone() -> None:
    send = Recorder(ok(spent="0.01", remaining="0.99"), ok(spent="0.05", remaining="0.95"))
    gw, lim = gateway(send)

    gw.chat("m", [{"role": "user", "content": "plan"}], max_tokens=10, what="plan")
    gw.draw("img", "p", what="illustration")

    assert lim.price_of("text") == Decimal("0.01") and lim.price_of("image") == Decimal("0.04")
    assert lim.price_of("vision") is None and lim.seconds_of("image") is not None


def test_a_price_is_not_learned_from_calls_that_overlapped() -> None:
    lim = Limits(budget_usd=Decimal(1), deadline_seconds=900)
    a, b = lim.begin_call(), lim.begin_call()  # two calls in the air together

    lim.end_call(a, "image", Decimal("0.04"), Decimal("0.96"), answered=True, ok=True)
    lim.end_call(b, "image", Decimal("0.08"), Decimal("0.92"), answered=True, ok=True)

    assert lim.price_of("image") is None and lim.seconds_of("image") is not None and lim.in_flight == 0


def test_a_refusal_teaches_a_price_to_nobody_but_its_numbers_are_taken() -> None:
    send = Recorder(refused("0"))
    gw, lim = gateway(send)

    with pytest.raises(AgentFailure) as raised:
        gw.draw("img", "p", what="illustration")

    assert (
        raised.value.code == Code.BUDGET_EXCEEDED and lim.price_of("image") is None and lim.remaining == Decimal("0.5")
    )


def test_the_price_is_the_dearest_of_the_last_three() -> None:
    lim = Limits(budget_usd=Decimal(1), deadline_seconds=900)
    spent = Decimal(0)
    for price in ("0.04", "0.05", "0.03", "0.03", "0.03"):
        flight = lim.begin_call()
        spent += Decimal(price)
        lim.end_call(flight, "image", spent, Decimal(1) - spent, answered=True, ok=True)

    assert lim.price_of("image") == Decimal("0.03")  # the 0.05 has left the window of three


# ---------------------------------------------------------- a call refused because neighbours hold the money
def test_a_call_refused_only_because_of_what_calls_beside_it_hold_waits_for_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "HOLD_WAIT_SECONDS", 5.0)
    send = Recorder(refused("0.05"), ok())
    gw, lim = gateway(send)
    neighbour = lim.begin_call()  # another call of the task is in the air and holds the money
    threading.Timer(0.15, lambda: lim.end_call(neighbour, "image", None, None, answered=False)).start()

    started = time.monotonic()
    result = gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert result.text() == "hello" and len(send.requests) == 2 and time.monotonic() - started >= 0.1


def test_a_refusal_with_nothing_held_is_final_at_once() -> None:
    send = Recorder(refused("0"), ok())
    gw, lim = gateway(send)
    lim.begin_call()  # a neighbour is in the air, but the gateway says it holds nothing

    with pytest.raises(AgentFailure) as raised:
        gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert raised.value.code == Code.BUDGET_EXCEEDED and len(send.requests) == 1


def test_a_refusal_with_holds_but_no_neighbour_of_ours_is_final_too() -> None:
    send = Recorder(refused("0.05"), ok())
    gw, _ = gateway(send)

    with pytest.raises(AgentFailure) as raised:
        gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert raised.value.code == Code.BUDGET_EXCEEDED and len(send.requests) == 1


def test_waiting_for_neighbours_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "HOLD_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(config, "HOLD_WAITS", 3)
    send = Recorder(*[refused("0.05")] * 10)
    gw, lim = gateway(send)
    lim.begin_call()  # a neighbour that never lands

    with pytest.raises(AgentFailure) as raised:
        gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert raised.value.code == Code.BUDGET_EXCEEDED and len(send.requests) == 4  # the first try and three more


def test_a_stopped_task_does_not_wait_for_neighbours() -> None:
    lim = Limits(budget_usd=Decimal(1), deadline_seconds=900)
    lim.begin_call()
    lim.stop()

    started = time.monotonic()
    lim.wait_quiet(30.0)

    assert time.monotonic() - started < 1.0


def test_a_hostile_answer_that_is_not_json_is_unusable_and_the_numbers_are_still_taken() -> None:
    send = Recorder(
        net.Response(200, {"x-tisney-spend-usd": "0.02", "x-tisney-budget-remaining-usd": "0.98"}, b"<html>")
    )
    gw, lim = gateway(send)

    with pytest.raises(UnusableAnswer):
        gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert lim.spent == Decimal("0.02")


@pytest.mark.parametrize("spend", ["nan", "-", "1e999", "$1", "", "0.01 usd"])
def test_a_spend_header_that_is_not_a_number_is_ignored_not_trusted(spend: str) -> None:
    send = Recorder(ok(spent=spend, remaining=spend))
    gw, lim = gateway(send)

    gw.chat("m", [{"role": "user", "content": "x"}], max_tokens=10, what="plan")

    assert lim.spent is None or lim.spent.is_finite()
