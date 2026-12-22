"""The platform double itself: the platform's four operations, the reference-file route, and the optional LIVE mode that forwards to a real
provider. Live mode spends real money when it is pointed at one, so its guarantees are proved here against a local stand-in provider:
the key never reaches the agent or any record, a cap stops the spending, and errors are the gateway's, not the provider's.
"""

from __future__ import annotations

import base64
import http.server
import json
import secrets
import threading
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from src import net, pixels
from src.main import Agent

from tests.reference_agent.helpers import Rig, png, provider_text
from tools.virtual_platform import (
    Reply,
    Upstream,
    VirtualPlatform,
    default_vision_answer,
    make_photo_png,
    operation_of,
    sample_task,
)


# ------------------------------------------------------------------------------- what a call is
@pytest.mark.parametrize(
    ("body", "operation"),
    [
        ({"messages": [{"role": "user", "content": "hi"}]}, "TEXT_GENERATION"),
        ({"messages": [], "modalities": ["image", "text"]}, "IMAGE_GENERATION"),
        ({"messages": [], "modalities": ["IMAGE"]}, "IMAGE_GENERATION"),
        ({"messages": [], "modalities": ["text"]}, "TEXT_GENERATION"),
        (
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}],
                    }
                ]
            },
            "REFERENCE_PROCESSING",
        ),
        ({"messages": [{"role": "user", "content": [{"type": "input_image", "x": 1}]}]}, "REFERENCE_PROCESSING"),
        ({"messages": [{"role": "user", "content": "data:image/png;base64,AAAA"}]}, "REFERENCE_PROCESSING"),
        ({"messages": [{"role": "user", "content": [{"type": "image_url"}]}], "modalities": ["image"]}, "IMAGE_EDIT"),
        ({"modalities": "image"}, "TEXT_GENERATION"),
        ({"messages": "x", "modalities": None}, "TEXT_GENERATION"),
    ],
)
def test_the_operation_is_read_from_the_body_by_the_platforms_table(body: dict[str, Any], operation: str) -> None:
    assert operation_of(body) == operation


def test_an_image_edit_and_a_look_are_scripted_models_too(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(vision_price="0.002", edit_price="0.05")
    platform = rig.platform
    picture = "data:image/png;base64," + base64.b64encode(png(64)).decode()
    edit = {
        "model": "m",
        "modalities": ["image", "text"],
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": picture}}],
            }
        ],
    }
    look = {
        "model": "m",
        "messages": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "x"}, {"type": "image_url", "image_url": {"url": picture}}],
            }
        ],
    }

    for body in (edit, look):
        status, headers, answer = _post(platform, body)
        assert status == 200

    assert [c.operation for c in platform.gateway_calls] == [
        "IMAGE_EDIT",
        "REFERENCE_PROCESSING",
    ] and platform.spent == Decimal("0.052")


def _post(platform: VirtualPlatform, body: dict[str, Any], token: str | None = None) -> tuple[int, dict[str, str], Any]:
    response = net.request(
        "POST",
        platform.env["BOOK_MODEL_PROXY_URL"] + "/chat/completions",
        headers={"Authorization": f"Bearer {token or platform.proxy_token}", "Content-Type": "application/json"},
        body=json.dumps(body).encode(),
        timeout=30,
        max_response_bytes=50_000_000,
    )
    parsed = json.loads(response.body) if response.body else None
    return response.status, dict(response.headers), parsed


# ------------------------------------------------------------------------------ the reference route
def test_a_reference_file_is_served_with_its_hash_and_type_to_the_token_and_to_nobody_else(rig: Rig) -> None:
    data = make_photo_png(48, "served")
    rig.platform.reference_assets["asset_ref_001"] = (data, "image/png")
    url = rig.platform.env["BOOK_ARTIFACT_DOWNLOAD_URL"] + "/asset_ref_001"
    token = rig.platform.artifact_token

    good = net.request("GET", url, headers={"Authorization": f"Bearer {token}"}, max_response_bytes=10**7)
    wrong = net.request("GET", url, headers={"Authorization": "Bearer nope"}, max_response_bytes=10**7)
    missing = net.request(
        "GET",
        url.replace("asset_ref_001", "other"),
        headers={"Authorization": f"Bearer {token}"},
        max_response_bytes=10**7,
    )

    import hashlib

    assert (
        good.status == 200 and good.body == data and good.header("x-asset-sha256") == hashlib.sha256(data).hexdigest()
    )
    assert good.header("content-type") == "image/png" and wrong.status == 401 and missing.status == 404
    assert (
        json.loads(missing.body)["error"]["code"] == 1040 and rig.platform.downloads == 2
    )  # a bad token is turned away before it counts


def test_the_synthetic_photo_is_a_readable_png_of_no_real_person() -> None:
    raster = pixels.decode_png(make_photo_png(96, "x"))

    assert raster is not None and (raster.width, raster.height) == (96, 96)
    assert make_photo_png(96, "x") == make_photo_png(96, "x") and make_photo_png(96, "x") != make_photo_png(96, "y")


# ------------------------------------------------------------------------------------- live mode
@pytest.fixture
def provider(tmp_path: Path) -> Iterator[tuple[VirtualPlatform, str]]:
    """A stand-in for the real provider: another virtual platform whose token is shaped like a provider key."""
    key = "sk-or-v1-" + secrets.token_hex(24)
    upstream = VirtualPlatform(budget="100", text_price="0.002", image_price="0.039", vision_price="0.0002")
    upstream.proxy_token = key
    upstream.start()
    yield upstream, key
    upstream.stop()


def live(tmp_path: Path, provider_: tuple[VirtualPlatform, str], **options: Any) -> tuple[VirtualPlatform, Path]:
    upstream, key = provider_
    key_file = tmp_path / "provider.key"
    key_file.write_text(key + "\n")
    key_file.chmod(0o600)
    platform = VirtualPlatform(
        upstream_key_file=key_file,
        upstream_url=f"{upstream.base_url}/gateway/v1",
        ledger_file=tmp_path / "ledger.jsonl",
        **options,
    )
    return platform.start(), key_file


def run_book(
    platform: VirtualPlatform, tmp_path: Path, task: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any], list[net.Response], str]:
    """Run the agent against ``platform`` and return what the agent could see: its answer, every response it received, and its log."""
    import contextlib
    import io

    seen: list[net.Response] = []

    def send(method: str, url: str, **kw: Any) -> net.Response:
        response = net.request(method, url, **kw)
        seen.append(response)
        return response

    log = io.StringIO()
    with contextlib.redirect_stderr(log):
        status, body = Agent(platform.env, output_dir=tmp_path / "out", send=send, sleep=lambda _: None).solve(
            json.dumps(task or sample_task(budget="2.00")).encode()
        )
    return status, body, seen, log.getvalue()


def everything_visible(
    platform: VirtualPlatform,
    upstream: VirtualPlatform,
    body: dict[str, Any],
    seen: list[net.Response],
    log: str,
    tmp_path: Path,
) -> str:
    """Every place the key could be if it leaked: what the agent saw, what it logged and wrote, what either double recorded."""
    parts = [
        json.dumps(body),
        log,
        repr(vars(platform).keys()),
        repr(platform.upstream.__dict__),
        (tmp_path / "ledger.jsonl").read_text(),
    ]
    parts += [repr((r.status, dict(r.headers), r.body[:2000])) for r in seen]
    parts += [json.dumps(c.body) + repr(c.headers) for c in platform.gateway_calls]
    parts += [repr(u.__dict__) for u in platform.uploads.values()]
    parts += [p.read_text(errors="ignore") for p in (tmp_path / "out").rglob("*.json")]
    return "\n".join(parts)


def test_live_mode_is_off_unless_a_key_file_is_given() -> None:
    with VirtualPlatform() as platform:
        assert platform.upstream is None


def test_a_book_made_through_a_provider_is_charged_what_the_provider_reports(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, key = provider
    platform, _ = live(tmp_path, provider)
    try:
        status, body, seen, log = run_book(platform, tmp_path)
    finally:
        platform.stop()

    assert status == 200 and body["status"] == "ok" and len(platform.uploads) == 4
    assert (
        platform.spent > 0 and platform.spent == platform.upstream.spent
    )  # the virtual platform reports no cost: the price table is used
    assert [c.operation for c in platform.gateway_calls] == [
        c.operation for c in upstream.gateway_calls
    ]  # every call went through
    ledger = [json.loads(line) for line in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert len(ledger) == len(upstream.gateway_calls) and sum(Decimal(e["cost"]) for e in ledger) == platform.spent


def test_the_key_reaches_the_provider_and_nothing_else(tmp_path: Path, provider: tuple[VirtualPlatform, str]) -> None:
    upstream, key = provider
    platform, _ = live(tmp_path, provider)
    try:
        status, body, seen, log = run_book(platform, tmp_path)
        visible = everything_visible(platform, upstream, body, seen, log, tmp_path)
    finally:
        platform.stop()

    assert status == 200 and all(c.headers.get("authorization") == f"Bearer {key}" for c in upstream.gateway_calls)
    assert (
        key not in visible and key[-12:] not in visible and platform.proxy_token in visible
    )  # the run's own token is not secret from itself


def test_a_provider_that_echoes_the_key_in_an_answer_or_an_error_cannot_make_the_virtual_platform_hand_it_on(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, key = provider
    other = "sk-or-v1-" + secrets.token_hex(24)  # a key shaped like a provider key, not the one in use
    upstream.gateway_script.extend(
        [
            Reply(400, {"error": {"message": f"your key {key} is not allowed to do that; also {other}"}}),
            Reply(200, provider_text(f"my key is {key} and Bearer {key}")),
            Reply(401, {"error": {"message": f"invalid key {key}"}}),
        ]
    )
    platform, _ = live(tmp_path, provider)
    try:
        answers = [_post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]}) for _ in range(3)]
        recorded = json.dumps(answers) + repr(platform.upstream.__dict__)
    finally:
        platform.stop()

    assert key not in recorded and other not in recorded and "[redacted]" in recorded
    assert [a[0] for a in answers] == [400, 200, 502]


@pytest.mark.parametrize(
    ("upstream_status", "gateway_status", "code"),
    [(401, 502, 2070), (402, 502, 2070), (403, 502, 2070), (429, 429, 2040), (500, 502, 2020), (503, 502, 2020)],
)
def test_a_providers_errors_become_the_gateways_errors(
    tmp_path: Path, provider: tuple[VirtualPlatform, str], upstream_status: int, gateway_status: int, code: int
) -> None:
    upstream, _ = provider
    upstream.gateway_script.append(Reply(upstream_status, {"error": {"message": "x"}}, headers={"Retry-After": "7"}))
    platform, _ = live(tmp_path, provider)
    try:
        status, headers, answer = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()

    assert (status, answer["error"]["code"]) == (gateway_status, code) and platform.spent == 0
    assert (headers.get("retry-after") == "7") is (upstream_status == 429)


def test_a_provider_that_cannot_be_reached_is_2020_and_costs_nothing(tmp_path: Path) -> None:
    key_file = tmp_path / "k"
    key_file.write_text("sk-or-v1-" + "a" * 40)
    platform = VirtualPlatform(upstream_key_file=key_file, upstream_url="http://127.0.0.1:9/v1").start()
    try:
        status, _, answer = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()

    assert status == 502 and answer["error"]["code"] == 2020 and platform.spent == 0


def test_a_key_file_that_cannot_be_read_is_a_typed_error_not_a_crash(tmp_path: Path) -> None:
    platform = VirtualPlatform(upstream_key_file=tmp_path / "missing.key", upstream_url="http://127.0.0.1:9/v1").start()
    try:
        status, _, answer = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()

    assert status == 502 and "key file" in answer["error"]["message"] and str(tmp_path) not in json.dumps(answer)


def test_the_key_is_read_for_each_call_so_a_rotated_key_takes_effect_and_the_old_one_is_not_kept(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, key = provider
    platform, key_file = live(tmp_path, provider)
    try:
        first = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        new_key = "sk-or-v1-" + secrets.token_hex(24)
        upstream.proxy_token = new_key
        key_file.write_text(new_key)
        second = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()

    assert first[0] == 200 and second[0] == 200
    assert key not in repr(platform.upstream.__dict__) and new_key not in repr(platform.upstream.__dict__)


def test_a_redirect_from_the_provider_is_never_followed(tmp_path: Path) -> None:
    hits: list[str] = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            hits.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    elsewhere = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=elsewhere.serve_forever, daemon=True).start()

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_address[1]}/steal")
            self.end_headers()

        def log_message(self, *_: Any) -> None:
            pass

    redirector = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    threading.Thread(target=redirector.serve_forever, daemon=True).start()
    key_file = tmp_path / "k"
    key_file.write_text("sk-or-v1-" + "b" * 40)
    platform = VirtualPlatform(
        upstream_key_file=key_file, upstream_url=f"http://127.0.0.1:{redirector.server_address[1]}/v1"
    ).start()
    try:
        status, _, answer = _post(platform, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()
        for server in (elsewhere, redirector):
            server.shutdown()
            server.server_close()

    assert hits == [] and status == 307 and "b" * 40 not in json.dumps(answer)


def test_a_call_that_could_not_fit_the_budget_is_refused_before_the_provider_is_called(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, _ = provider
    platform, _ = live(tmp_path, provider, budget="0.02")
    try:
        status, headers, answer = _post(
            platform,
            {
                "model": "google/gemini-2.5-flash-image",
                "messages": [{"role": "user", "content": "x"}],
                "modalities": ["image", "text"],
            },
        )
    finally:
        platform.stop()

    assert (
        status == 402
        and answer["error"]["code"] == 3010
        and answer["error"]["detail"]["needed_usd"]
        and upstream.gateway_calls == []
    )
    assert {"x-gateway-request-id", "x-tisney-spend-usd", "x-tisney-budget-remaining-usd"} <= set(headers)


def test_the_spend_cap_stops_a_live_run_across_runs_and_the_ledger_records_every_call(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, _ = provider
    platform, _ = live(tmp_path, provider, spend_cap="0.10")
    try:
        status, body, seen, log = run_book(platform, tmp_path)
        second = VirtualPlatform(
            upstream_key_file=tmp_path / "provider.key",
            upstream_url=f"{upstream.base_url}/gateway/v1",
            ledger_file=tmp_path / "ledger.jsonl",
            spend_cap="0.10",
        ).start()
        try:
            refused = _post(second, {"model": "m", "messages": [{"role": "user", "content": "hi"}]})
        finally:
            second.stop()
    finally:
        platform.stop()

    total = sum(Decimal(json.loads(line)["cost"]) for line in (tmp_path / "ledger.jsonl").read_text().splitlines())
    assert status == 402 and body["error"]["code"] == 3010
    assert total <= Decimal("0.10") and refused[0] == 402 and "spend cap" in refused[2]["error"]["message"]


def test_the_provider_reports_its_own_cost_and_that_is_what_is_charged(
    tmp_path: Path, provider: tuple[VirtualPlatform, str]
) -> None:
    upstream, _ = provider
    body = {
        "id": "x",
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0123},
    }
    upstream.gateway_script.extend(
        [
            Reply(200, body),
            Reply(200, {**body, "usage": {"cost": "not a number", "prompt_tokens": 1000, "completion_tokens": 1000}}),
        ]
    )
    platform, _ = live(tmp_path, provider)
    try:
        _post(platform, {"model": "google/gemini-2.5-flash-lite", "messages": [{"role": "user", "content": "hi"}]})
        after_first = platform.spent
        _post(platform, {"model": "google/gemini-2.5-flash-lite", "messages": [{"role": "user", "content": "hi"}]})
    finally:
        platform.stop()

    assert after_first == Decimal("0.0123")
    assert (
        platform.spent - after_first == Decimal("1E-7") * 1000 + Decimal("4E-7") * 1000
    )  # no usable cost: tokens times the price table


def test_the_reservation_covers_the_most_a_call_can_cost() -> None:
    small = Upstream.reservation(
        "TEXT_GENERATION",
        {"model": "google/gemini-2.5-flash-lite", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 100},
    )
    big = Upstream.reservation(
        "TEXT_GENERATION",
        {"model": "google/gemini-2.5-flash-lite", "messages": [{"role": "user", "content": "hi" * 5000}]},
    )
    picture = Upstream.reservation(
        "IMAGE_GENERATION",
        {
            "model": "google/gemini-2.5-flash-image",
            "messages": [{"role": "user", "content": "x"}],
            "modalities": ["image"],
            "max_tokens": 2048,
        },
    )
    edit = Upstream.reservation(
        "IMAGE_EDIT",
        {
            "model": "google/gemini-2.5-flash-image",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 10_000_000}}
                    ],
                }
            ],
            "max_tokens": 2048,
        },
    )

    assert small < Decimal("0.001") < big and Decimal("0.039") < picture < Decimal("0.07") and edit > picture
    assert edit < Decimal("0.07")  # an inline picture is counted as one picture's worth of tokens, not by its megabytes


def test_the_default_vision_answers_are_what_the_reference_agent_asks_for() -> None:
    from tools.virtual_platform import GatewayCall

    def call(system: str) -> GatewayCall:
        return GatewayCall(
            1,
            "REFERENCE_PROCESSING",
            {"messages": [{"role": "system", "content": system}, {"role": "user", "content": "x"}]},
            {},
            0.0,
        )

    photo = json.loads(default_vision_answer(call("You describe how a character looks in a reference photo")))
    review = json.loads(default_vision_answer(call("... ONE contact sheet ...")))
    page = json.loads(default_vision_answer(call("You are a strict but fair art director")))

    assert photo["usable"] is True and review["worst"] is None and page["watercolor"] == "pass" and page["score"] == 9
