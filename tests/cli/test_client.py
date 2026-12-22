"""The platform client: the exact bytes that are signed, the exact request that is sent, and where a key may go.

The expected strings are written out from the platform's published rules for an upload; nothing here imports the server.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Iterator
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from bittensor_wallet import Keypair

from tisney_cli.client import (
    ClientError,
    PlatformClient,
    check_payment_ref,
    check_submission_id,
    may_carry_a_key,
    parse_server_url,
    read_message,
    upload_message,
)

HOTKEY = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"  # the public test account //Alice
NONCE = "Ab3_-" * 6 + "xy"
NOW = 1_700_000_000
SUBMISSION = "3ecf2b49-ff3c-4605-a94f-42bef163eccb"
ARCHIVE = b"PK\x03\x04 a pretend archive \x00\xff"
DIGEST = hashlib.sha256(ARCHIVE).hexdigest()
KEY = "sk-or-v1-" + "0" * 64


class RecordingSigner:
    ss58_address = HOTKEY

    def __init__(self) -> None:
        self.signed: list[bytes] = []

    def sign(self, data: bytes) -> bytes:
        self.signed.append(data)
        return bytes(range(64))


class Sent:
    """A transport that keeps what was sent and answers 200."""

    def __init__(self, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status, self.headers = status, headers or {}
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return httpx.Response(self.status, json={}, headers=self.headers)


def client_of(sent: Sent, signer: object | None = None, url: str = "https://platform.test") -> PlatformClient:
    return PlatformClient(
        parse_server_url(url),
        signer or RecordingSigner(),
        transport=sent.transport,
        clock=lambda: NOW + 0.9,
        nonce=lambda: NONCE,
    )


def form_of(request: httpx.Request) -> dict[str, tuple[str | None, bytes]]:
    """``{part name: (file name, bytes)}`` of a multipart body."""
    head = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
    message = BytesParser(policy=HTTP).parsebytes(head + request.content)
    return {
        part.get_param("name", header="content-disposition"): (part.get_filename(), part.get_payload(decode=True))
        for part in message.iter_parts()
    }


# ------------------------------------------------------------------------------------------ the signed bytes
def test_the_upload_signs_exactly_the_documented_line() -> None:
    signer, sent = RecordingSigner(), Sent()
    client_of(sent, signer).upload(ARCHIVE, filename="agent.zip", api_key=KEY, payment_ref="credit:a81.0_b-c")

    line = f"tisney-upload:v1|{HOTKEY}|{DIGEST}|2D_WATERCOLOR|credit:a81.0_b-c|{NONCE}|{NOW}"
    assert signer.signed == [line.encode("ascii")]


def test_the_upload_sends_the_documented_parts_and_the_key_only_in_the_body() -> None:
    sent = Sent()
    client_of(sent).upload(ARCHIVE, filename="agent.zip", api_key=KEY, payment_ref="ref-1")

    [request] = sent.requests
    assert (request.method, str(request.url)) == ("POST", "https://platform.test/v1/submissions")
    form = form_of(request)
    assert form.pop("archive") == ("agent.zip", ARCHIVE)
    assert {name: value.decode() for name, (_, value) in form.items()} == {
        "hotkey": HOTKEY,
        "signature": bytes(range(64)).hex(),
        "nonce": NONCE,
        "timestamp": str(NOW),
        "challenge_id": "2D_WATERCOLOR",
        "payment_ref": "ref-1",
        "archive_sha256": DIGEST,
        "api_key": KEY,
    }
    assert KEY not in str(request.url) and all(KEY not in value for value in request.headers.values())


@pytest.mark.parametrize(
    ("call", "path", "query"),
    [
        (lambda c: c.submission(SUBMISSION.upper()), f"/v1/submissions/{SUBMISSION}", b""),
        (lambda c: c.screening(SUBMISSION), f"/v1/submissions/{SUBMISSION}/screening", b""),
        (lambda c: c.cooldown(), f"/v1/hotkeys/{HOTKEY}/cooldown", b"challenge_id=2D_WATERCOLOR"),
        (lambda c: c.credits(), f"/v1/hotkeys/{HOTKEY}/credits", b""),
        (lambda c: c.payment("credit:abc"), "/v1/payments/credit:abc", b""),
    ],
)
def test_a_read_signs_the_method_and_the_path_without_the_query(call, path: str, query: bytes) -> None:
    signer, sent = RecordingSigner(), Sent()
    call(client_of(sent, signer))

    [request] = sent.requests
    assert signer.signed == [f"tisney-read:v1|{HOTKEY}|GET|{path}|{NONCE}|{NOW}".encode("ascii")]
    assert request.url.raw_path == path.encode() + (b"?" + query if query else b"")
    assert {name: request.headers[name] for name in ("x-hotkey", "x-nonce", "x-timestamp", "x-signature")} == {
        "x-hotkey": HOTKEY,
        "x-nonce": NONCE,
        "x-timestamp": str(NOW),
        "x-signature": bytes(range(64)).hex(),
    }


def test_a_real_hotkey_signature_verifies_over_those_bytes() -> None:
    keypair = Keypair.create_from_uri("//Alice")
    sent = Sent()
    client = client_of(sent, keypair)
    client.upload(ARCHIVE, filename="agent.zip", api_key=KEY, payment_ref="ref-1")
    client.credits()

    upload, read = sent.requests
    signature = form_of(upload)["signature"][1].decode()
    expected = upload_message(
        hotkey=HOTKEY,
        archive_sha256=DIGEST,
        challenge_id="2D_WATERCOLOR",
        payment_ref="ref-1",
        nonce=NONCE,
        timestamp=NOW,
    )
    verifier = Keypair(ss58_address=HOTKEY)
    assert len(signature) == 128 and verifier.verify(expected, bytes.fromhex(signature))
    expected = read_message(
        hotkey=HOTKEY, method="GET", path=f"/v1/hotkeys/{HOTKEY}/credits", nonce=NONCE, timestamp=NOW
    )
    assert verifier.verify(expected, bytes.fromhex(read.headers["x-signature"]))


def test_every_request_has_a_fresh_nonce() -> None:
    sent = Sent()
    client = PlatformClient(parse_server_url("https://platform.test"), RecordingSigner(), transport=sent.transport)
    client.credits()
    client.credits()

    first, second = (r.headers["x-nonce"] for r in sent.requests)
    assert first != second and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", first)


# ------------------------------------------------------------------------------------------ what may be asked
@pytest.mark.parametrize("reference", ["", "a|b", "a b", "a/b", "../credits", ".", "..", "x" * 129, "ref\n"])
def test_a_payment_reference_that_could_change_the_signed_line_or_the_path_is_refused(reference: str) -> None:
    with pytest.raises(ClientError):
        check_payment_ref(reference)


@pytest.mark.parametrize("value", ["", "1", "../../v1/hotkeys", "not-a-uuid"])
def test_a_submission_id_must_be_a_uuid(value: str) -> None:
    with pytest.raises(ClientError):
        check_submission_id(value)


# ------------------------------------------------------------------------------------------ where a key may go
@pytest.mark.parametrize(
    "url",
    [
        "https://platform.test",
        "https://8.8.8.8:8443",
        "http://localhost:8000",
        "http://LOCALHOST",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://10.1.2.3",
        "http://172.31.255.1",
        "http://192.168.1.20:9000",
        "http://[fd12:3456::1]",
        "http://[::ffff:192.168.0.1]",
    ],
)
def test_a_key_may_go_over_https_or_to_this_machine_and_private_addresses(url: str) -> None:
    assert may_carry_a_key(parse_server_url(url))


@pytest.mark.parametrize(
    "url",
    [
        "http://platform.test",
        "http://8.8.8.8",
        "http://172.32.0.1",
        "http://192.169.0.1",
        "http://169.254.169.254",
        "http://0.0.0.0:8000",
        "http://[2001:db8::1]",
        "http://[::ffff:8.8.8.8]",
        "http://localhost.evil.test",
        "http://127.0.0.1.evil.test",
        "http://2130706433",
    ],
)
def test_a_key_is_never_sent_over_plain_http_anywhere_else(url: str) -> None:
    sent = Sent()
    client = client_of(sent, url=url)

    assert not may_carry_a_key(client.url)
    with pytest.raises(ClientError, match="plain http"):
        client.upload(ARCHIVE, filename="agent.zip", api_key=KEY, payment_ref="ref-1")
    assert sent.requests == []


@pytest.mark.parametrize(
    "url", ["platform.test", "ftp://platform.test", "https://", "https://user:pw@platform.test", "https://a.test/?x=1"]
)
def test_an_address_that_is_not_a_plain_server_address_is_refused_without_repeating_it(url: str) -> None:
    with pytest.raises(ClientError) as refused:
        parse_server_url(url)
    assert "pw" not in str(refused.value)


def test_a_redirect_is_not_followed() -> None:
    sent = Sent(307, {"location": "http://elsewhere.test/v1/submissions"})
    response = client_of(sent).upload(ARCHIVE, filename="agent.zip", api_key=KEY, payment_ref="ref-1")

    assert response.status_code == 307 and len(sent.requests) == 1


@pytest.fixture
def local_server() -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_proxy_from_the_environment_is_not_used_for_plain_http(monkeypatch, local_server: str) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")  # nothing listens there
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    with PlatformClient(parse_server_url(local_server), RecordingSigner()) as client:
        assert client.credits().status_code == 200
