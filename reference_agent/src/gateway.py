"""The model gateway: the only way to a model, with the run's own short-lived token and never a provider key.

``BOOK_MODEL_PROXY_URL`` is an OpenRouter-compatible base URL; this client uses one route, ``POST <base>/chat/completions``, for words,
for looking at a picture and for painting one. The platform reads what a call is from its body and prices it with the round's rate card:

=======================  ==========================================  ===============================
this client's call       what the body holds                         the platform's operation
=======================  ==========================================  ===============================
``chat`` (a plan)        text                                        ``TEXT_GENERATION``
``chat`` (a critic)      text and a picture                          ``REFERENCE_PROCESSING``
``draw``                 ``modalities`` with ``image``               ``IMAGE_GENERATION``
``draw`` with reference  ``modalities`` with ``image`` and a picture ``IMAGE_EDIT``
=======================  ==========================================  ===============================

The platform holds back the most a call can cost and refuses it BEFORE the provider is called if that does not fit the budget
(``402``, registry ``3010``). Every answer says what the run has spent and what is left; this class passes both to
:class:`~src.limits.Limits`, which is how the agent stops cleanly and learns what each kind of call costs.

What an error from the gateway means to the agent (the registry error object is ``{"error": {"code", "name", "message", ...}}``):

======================  =====================================  ==============================================
the gateway said        the agent answers                      and does what first
======================  =====================================  ==============================================
401 / 2010              2010 PROXY_AUTH_FAILED                 nothing: a rejected token stays rejected
402 / 3010              3010 BUDGET_EXCEEDED                   nothing: it is the stop the budget asks for
403 / 3020              3020 DEADLINE_EXCEEDED                 nothing
403 / 2060 (model)      4010 GENERATION_FAILED                 nothing: the model is not approved or priced
404 (no such route)     2030 INVALID_PROXY_URL_SETTING         nothing: the URL is wrong
408, 429 / 2040         2040 PROVIDER_RATE_LIMIT               waits (``Retry-After``) and repeats, 3 tries
500, 502, 503, 504      2020 PROVIDER_UNAVAILABLE              waits and repeats, 3 tries
502 / 2070 (the key)    2020 PROVIDER_UNAVAILABLE              nothing: the provider rejected the miner's key
422 / 1020              9010 INTERNAL_AGENT_ERROR              nothing: the request itself was refused
any other 4xx           4010 GENERATION_FAILED                 nothing: the provider refused this request
no answer at all        2020 PROVIDER_UNAVAILABLE              waits and repeats, 3 tries
======================  =====================================  ==============================================
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from src import config, net
from src.errors import AgentFailure, Code
from src.images import decode_data_url, image_info
from src.limits import Limits
from src.logs import log

_TOKEN = re.compile(r"^[A-Za-z0-9._~+/=:\-]{8,512}$")


class UnusableAnswer(Exception):  # noqa: N818 (a fact about one answer, not a failure of the agent)
    """The gateway answered 200, but what the provider sent is not what was asked for (no JSON, no text, no picture).

    The call was paid for. The caller decides whether it has a repair left."""


@dataclass(frozen=True)
class Answer:
    body: dict[str, Any]
    request_id: (
        str | None
    )  # ``X-Gateway-Request-Id``: the call's number, which an upload may name as the call that made the file

    def _choice(self) -> dict[str, Any]:
        choices = self.body.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            raise UnusableAnswer("the provider's answer has no choice")
        return choice

    def _message(self) -> dict[str, Any]:
        message = self._choice().get("message")
        if not isinstance(message, dict):
            raise UnusableAnswer("the provider's answer has no message")
        return message

    def finish_reason(self) -> str:
        """Why the model stopped, in the provider's words: ``stop``, ``length`` (cut off), ``content_filter``, ..."""
        try:
            reason = self._choice().get("finish_reason")
        except UnusableAnswer:
            return ""
        return reason.lower() if isinstance(reason, str) else ""

    def refusal(self) -> str:
        """What the model said when it declined (a ``refusal`` field, or a safety stop), or an empty text."""
        try:
            said = self._message().get("refusal")
        except UnusableAnswer:
            return ""
        if isinstance(said, str) and said.strip():
            return said.strip()[:200]
        return "the provider's safety filter stopped the answer" if self.finish_reason() == "content_filter" else ""

    def text(self) -> str:
        content = self._message().get("content")
        if isinstance(content, dict):
            content = [content]
        if isinstance(content, list):  # some providers answer with a list of parts
            content = "".join(
                p["text"]
                for p in content
                if isinstance(p, dict)
                and p.get("type") in (None, "text", "output_text")
                and isinstance(p.get("text"), str)
            )
        if not isinstance(content, str) or not content.strip():
            reason = self.refusal()
            raise UnusableAnswer(f"the model declined: {reason}" if reason else "the provider's answer has no text")
        return content

    def image(self, max_bytes: int) -> bytes:
        """The first picture of the answer, decoded; never fetched from a URL."""
        message = self._message()
        for candidate in _picture_candidates(message):
            data = decode_data_url(candidate, max_bytes) or _bare_base64(candidate, max_bytes)
            if data:
                return data
        reason = self.refusal()
        raise UnusableAnswer(f"the model declined: {reason}" if reason else "the provider's answer holds no picture")


def _urls_in(part: Any) -> list[str]:
    """The picture strings one entry of ``images`` or one content part may carry, in the shapes providers use."""
    if isinstance(part, str):
        return [part]
    if not isinstance(part, dict):
        return []
    found: list[str] = []
    link = part.get("image_url")
    if isinstance(link, dict) and isinstance(link.get("url"), str):
        found.append(link["url"])
    elif isinstance(link, str):
        found.append(link)
    for name in ("url", "b64_json", "data"):
        if isinstance(part.get(name), str):
            found.append(part[name])
    return found


def _picture_candidates(message: dict[str, Any]) -> list[str]:
    found: list[str] = []
    images = message.get("images")
    for part in images if isinstance(images, list) else []:
        found += _urls_in(part)
    content = message.get("content")
    for part in content if isinstance(content, list) else []:
        if isinstance(part, dict) and part.get("type") in ("image_url", "output_image", "image", "input_image"):
            found += _urls_in(part)
    return found


def _bare_base64(text: str, max_bytes: int) -> bytes | None:
    """A picture sent as plain base64 without the ``data:`` prefix (some providers do): taken only if the bytes are really a picture."""
    if text.startswith("data:") or len(text) < 64 or len(text) > max_bytes * 4 // 3 + 16:
        return None
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if image_info(data) is not None else None


def _amount(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(value.strip())
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _registry_error(response: net.Response) -> dict[str, Any]:
    """The ``error`` object of a registry-shaped answer, or ``{}`` (a body that is not one is not trusted to say anything)."""
    try:
        parsed = json.loads(response.body[:65536])
    except ValueError:
        return {}
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return error if isinstance(error, dict) else {}


def check_token(token: str | None, name: str) -> str:
    if not token or not _TOKEN.match(token):
        raise AgentFailure(Code.PROXY_AUTH_FAILED, f"{name} is missing or is not a token.", setting=name)
    return token


def picture_part(mime: str, data: bytes) -> dict[str, Any]:
    """A message part that carries a picture inline (the only way a picture reaches a model: there is no route to fetch one)."""
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}}


def _holds_picture(messages: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(m.get("content"), list)
        and any(isinstance(p, dict) and p.get("type") in ("image_url", "input_image") for p in m["content"])
        for m in messages
    )


class Gateway:
    def __init__(
        self,
        base_url: str,
        token: str,
        limits: Limits,
        *,
        clock: Callable[[], float] = time.monotonic,
        send: Callable[..., net.Response] = net.request,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._token = token
        self._limits = limits
        self._clock = clock
        self._send = send

    # ---------------------------------------------------------------------------------- the calls
    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        what: str,
        temperature: float = 0.7,
        **detail: Any,
    ) -> Answer:
        """Words in, words out. A message that holds a picture makes it a looking call (the platform prices it ``REFERENCE_PROCESSING``)."""
        kind = "vision" if _holds_picture(messages) else "text"
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
        return self._post(body, what, kind, detail)

    def draw(
        self,
        model: str,
        prompt: str,
        *,
        what: str,
        references: tuple[tuple[str, bytes], ...] = (),
        max_tokens: int | None = None,
        **detail: Any,
    ) -> Answer:
        """One picture. With ``references`` (``(mime type, bytes)``) it is an image edit: the pictures go with the words. ``max_tokens`` is
        the most the answer may hold (a picture counts as about 1300 tokens): the platform holds back money for the most a call could cost,
        and without a limit of its own it assumes 8192 output tokens, which is several cents more than a picture costs."""
        content: Any = prompt
        if references:
            content = [{"type": "text", "text": prompt}] + [picture_part(mime, data) for mime, data in references]
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "modalities": ["image", "text"],
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        return self._post(body, what, "edit" if references else "image", detail)

    # ------------------------------------------------------------------------------------ inside
    def _post(self, body: dict[str, Any], what: str, kind: str, detail: dict[str, Any]) -> Answer:
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        previous: str | None = None
        attempt, waited = 0, 0
        while attempt < config.TRANSIENT_ATTEMPTS:
            attempt += 1
            self._limits.before_call(what, **detail)
            started = self._clock()
            sent = {**headers, **({"X-Tisney-Retry-Of": previous} if previous else {})}
            flight = self._limits.begin_call()
            try:
                response = self._send(
                    "POST",
                    self._url,
                    headers=sent,
                    body=payload,
                    timeout=self._limits.call_timeout(config.CALL_TIMEOUT_SECONDS),
                    max_response_bytes=config.MAX_GATEWAY_RESPONSE_BYTES,
                )
            except net.NetworkError as error:
                self._limits.end_call(flight, kind, None, None, answered=False)
                failure = AgentFailure(
                    Code.PROVIDER_UNAVAILABLE,
                    f"The gateway did not answer ({error.kind}).",
                    operation=what,
                    attempt=attempt,
                    **detail,
                )
                log("gateway.no_answer", level="warning", operation=what, kind=error.kind, attempt=attempt)
                if attempt == config.TRANSIENT_ATTEMPTS:
                    raise failure from None
                self._limits.pause(config.BACKOFF_SECONDS * 2 ** (attempt - 1))
                continue
            except BaseException:
                self._limits.end_call(flight, kind, None, None, answered=False)
                raise
            request_id = response.header("x-gateway-request-id")
            ok = 200 <= response.status < 300
            self._limits.end_call(
                flight,
                kind,
                _amount(response.header("x-tisney-spend-usd")),
                _amount(response.header("x-tisney-budget-remaining-usd")),
                answered=True,
                ok=ok,
            )
            log(
                "gateway.call",
                operation=what,
                kind=kind,
                status=response.status,
                request_id=request_id,
                spent_usd=response.header("x-tisney-spend-usd"),
                remaining_usd=response.header("x-tisney-budget-remaining-usd"),
                seconds=round(self._clock() - started, 2),
                attempt=attempt,
                **{k: v for k, v in detail.items() if isinstance(v, (str, int))},
            )
            if ok:
                try:
                    parsed = json.loads(response.body)
                except ValueError:
                    raise UnusableAnswer("the provider's answer is not JSON") from None
                if not isinstance(parsed, dict):
                    raise UnusableAnswer("the provider's answer is not a JSON object")
                return Answer(parsed, request_id)
            failure, wait = self._classify(response, what, detail, attempt)
            if self._held_by_neighbours(failure) and waited < config.HOLD_WAITS:
                waited += (
                    1  # not a failed attempt: the call did not fit only because the calls beside it hold the money
                )
                attempt -= 1
                log("gateway.waiting_for_holds", operation=what, waited=waited, in_flight=self._limits.in_flight)
                self._limits.wait_quiet(
                    min(config.HOLD_WAIT_SECONDS, max(0.0, self._limits.seconds_left() - config.MIN_CALL_SECONDS))
                )
                continue
            if wait is None or attempt == config.TRANSIENT_ATTEMPTS:
                raise failure
            previous = request_id or previous
            self._limits.pause(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    def _held_by_neighbours(self, failure: AgentFailure) -> bool:
        """Is this a ``3010`` that other calls of this task could cure by landing: the gateway says part of the budget is held back for
        calls in flight, and some of them are ours?"""
        if failure.code != Code.BUDGET_EXCEEDED or self._limits.in_flight == 0:
            return False
        held = _amount(str(failure.detail.get("reserved_usd")))
        return held is not None and held > 0

    @staticmethod
    def _classify(
        response: net.Response, what: str, detail: dict[str, Any], attempt: int
    ) -> tuple[AgentFailure, float | None]:
        """The typed failure for an error answer, and how long to wait before repeating the call (``None``: do not repeat)."""
        error = _registry_error(response)
        code = error.get("code") if isinstance(error.get("code"), int) else None
        status = response.status
        message = error.get("message") if isinstance(error.get("message"), str) else ""
        facts: dict[str, Any] = {
            "operation": what,
            "http_status": status,
            "gateway_code": code,
            "attempt": attempt,
            **detail,
        }
        extra = error.get("detail") if isinstance(error.get("detail"), dict) else {}
        retry_after = response.header("retry-after")
        wait = float(retry_after) if retry_after and retry_after.strip().isdigit() else None

        if status == 401 or code == 2010:
            return AgentFailure(Code.PROXY_AUTH_FAILED, "The gateway rejected the run's token.", **facts), None
        if status == 402 or code == 3010:
            budget = {k: extra.get(k) for k in ("budget_usd", "spent_usd", "reserved_usd", "needed_usd")}
            return AgentFailure(
                Code.BUDGET_EXCEEDED,
                "The gateway refused the call: it does not fit the generation budget.",
                **facts,
                **budget,
            ), None
        if code == 3020:
            return AgentFailure(
                Code.DEADLINE_EXCEEDED, "The gateway refused the call: the run's deadline has passed.", **facts
            ), None
        if status == 404:
            return AgentFailure(
                Code.INVALID_PROXY_URL_SETTING, "The gateway has no such route: check BOOK_MODEL_PROXY_URL.", **facts
            ), None
        if status == 403:
            return AgentFailure(
                Code.GENERATION_FAILED, f"The gateway refused the call ({message or 'not approved'}).", **facts
            ), None
        if status in (408, 429) or code == 2040:
            return AgentFailure(
                Code.PROVIDER_RATE_LIMIT, "The provider is limiting the calls.", **facts
            ), wait if wait is not None else config.BACKOFF_SECONDS * 2 ** (attempt - 1)
        if code == 2070:
            return AgentFailure(
                Code.PROVIDER_UNAVAILABLE, "The provider rejected the key of this submission.", **facts
            ), None
        if status >= 500 or code in (2020, 9020, 9030):
            return AgentFailure(
                Code.PROVIDER_UNAVAILABLE, "The provider or the gateway failed.", **facts
            ), wait if wait is not None else config.BACKOFF_SECONDS * 2 ** (attempt - 1)
        if status in (400, 413, 415, 422) and code == 1020:
            return AgentFailure(
                Code.INTERNAL_AGENT_ERROR, f"The gateway refused the request as malformed ({message}).", **facts
            ), None
        return AgentFailure(
            Code.GENERATION_FAILED, f"The provider refused the request ({message or 'HTTP ' + str(status)}).", **facts
        ), None
