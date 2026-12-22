"""Client of the Tisney platform's miner API: a signed upload and signed reads.

* Upload: ``POST /v1/submissions`` (multipart). The hotkey signs
  ``tisney-upload:v1|hotkey|sha256|challenge|payment_ref|nonce|timestamp``.
* Reads: ``GET`` with ``X-Hotkey``, ``X-Signature``, ``X-Nonce`` and ``X-Timestamp``. The hotkey signs
  ``tisney-read:v1|hotkey|METHOD|path|nonce|timestamp``; the path is signed without its query string.

The signature is sr25519, sent as 128 hex characters. There is no default server address, the provider key goes nowhere but
into the body of the upload request, and redirects are never followed.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import secrets
import time
import uuid
from collections.abc import Callable
from typing import Protocol

import httpx

CHALLENGE_ID = "2D_WATERCOLOR"
UPLOAD_DOMAIN = "tisney-upload:v1"
READ_DOMAIN = "tisney-read:v1"

_PAYMENT_REF = re.compile(r"[A-Za-z0-9._:-]{1,128}")
#: where a key may go without TLS: this machine and private networks
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7")
)
_READ_TIMEOUT = httpx.Timeout(60.0, connect=15.0)
_UPLOAD_TIMEOUT = httpx.Timeout(300.0, connect=15.0)


class ClientError(Exception):
    """Something is wrong on the miner's side; the message is safe to show and nothing was sent."""


class Signer(Protocol):
    """The part of a ``bittensor_wallet.Keypair`` that is used."""

    @property
    def ss58_address(self) -> str: ...

    def sign(self, data: bytes) -> bytes: ...


# ------------------------------------------------------------------------------------------ the server's address
def parse_server_url(value: str) -> httpx.URL:
    """The server address as the HTTP client itself reads it (so that what is checked is what is contacted)."""
    try:
        url = httpx.URL(value.strip())
    except httpx.InvalidURL:
        raise ClientError("The server URL is not a valid URL.") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise ClientError("The server URL must look like https://host or https://host:port.")
    if url.userinfo or url.query or url.fragment:
        raise ClientError("The server URL must not hold a user name, a password, a query or a fragment.")
    return url


def may_carry_a_key(url: httpx.URL) -> bool:
    """https, or plain http to ``localhost`` or to a loopback or private IP address. Any other host name is refused over
    http even if it resolves to a private address: what a name resolves to is not under the miner's control."""
    if url.scheme == "https":
        return True
    if url.host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(url.host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return any(address in network for network in _PRIVATE_NETWORKS)


# ------------------------------------------------------------------------------------------ what is signed
def check_payment_ref(reference: str) -> str:
    """The characters the platform allows. It also keeps ``|`` out of the signed line and ``/`` out of a URL path."""
    if not _PAYMENT_REF.fullmatch(reference) or reference in (".", ".."):
        raise ClientError("A payment reference is 1 to 128 of the characters A-Z a-z 0-9 . _ : -")
    return reference


def check_submission_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ClientError("A submission id looks like 3ecf2b49-ff3c-4605-a94f-42bef163eccb.") from None


def upload_message(
    *, hotkey: str, archive_sha256: str, challenge_id: str, payment_ref: str, nonce: str, timestamp: int
) -> bytes:
    fields = (
        UPLOAD_DOMAIN,
        hotkey,
        archive_sha256,
        challenge_id,
        check_payment_ref(payment_ref),
        nonce,
        str(timestamp),
    )
    return "|".join(fields).encode("ascii")


def read_message(*, hotkey: str, method: str, path: str, nonce: str, timestamp: int) -> bytes:
    return "|".join((READ_DOMAIN, hotkey, method, path, nonce, str(timestamp))).encode("ascii")


def _new_nonce() -> str:
    return secrets.token_urlsafe(24)


class PlatformClient:
    def __init__(
        self,
        url: httpx.URL,
        signer: Signer,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        nonce: Callable[[], str] = _new_nonce,
    ) -> None:
        self.url = url
        self.hotkey = signer.ss58_address
        self._signer = signer
        self._clock = clock
        self._nonce = nonce
        # A proxy named in the environment would be handed a plain-http request, key and all, so none is used for http.
        # Through a proxy, https stays encrypted end to end.
        self._http = httpx.Client(
            base_url=url, transport=transport, follow_redirects=False, trust_env=url.scheme == "https"
        )

    def __enter__(self) -> PlatformClient:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _sign(self, message: bytes) -> str:
        return bytes(self._signer.sign(message)).hex()

    # -------------------------------------------------------------------------------- the upload
    def upload(self, archive: bytes, *, filename: str, api_key: str, payment_ref: str) -> httpx.Response:
        if not may_carry_a_key(self.url):
            raise ClientError(
                "Refusing to send your API key over plain http to this host. Use an https:// address "
                "(plain http is allowed only for localhost and for loopback or private IP addresses)."
            )
        digest = hashlib.sha256(archive).hexdigest()
        nonce, timestamp = self._nonce(), int(self._clock())
        message = upload_message(
            hotkey=self.hotkey,
            archive_sha256=digest,
            challenge_id=CHALLENGE_ID,
            payment_ref=payment_ref,
            nonce=nonce,
            timestamp=timestamp,
        )
        form = {
            "hotkey": self.hotkey,
            "signature": self._sign(message),
            "nonce": nonce,
            "timestamp": str(timestamp),
            "challenge_id": CHALLENGE_ID,
            "payment_ref": payment_ref,
            "archive_sha256": digest,
            "api_key": api_key,
        }
        files = {"archive": (filename, archive, "application/octet-stream")}
        return self._http.post("/v1/submissions", data=form, files=files, timeout=_UPLOAD_TIMEOUT)

    # -------------------------------------------------------------------------------- the reads
    def _get(self, path: str, params: dict[str, str] | None = None) -> httpx.Response:
        nonce, timestamp = self._nonce(), int(self._clock())
        message = read_message(hotkey=self.hotkey, method="GET", path=path, nonce=nonce, timestamp=timestamp)
        headers = {
            "X-Hotkey": self.hotkey,
            "X-Nonce": nonce,
            "X-Timestamp": str(timestamp),
            "X-Signature": self._sign(message),
        }
        return self._http.get(path, params=params, headers=headers, timeout=_READ_TIMEOUT)

    def submission(self, submission_id: str) -> httpx.Response:
        return self._get(f"/v1/submissions/{check_submission_id(submission_id)}")

    def screening(self, submission_id: str) -> httpx.Response:
        return self._get(f"/v1/submissions/{check_submission_id(submission_id)}/screening")

    def cooldown(self) -> httpx.Response:
        return self._get(f"/v1/hotkeys/{self.hotkey}/cooldown", {"challenge_id": CHALLENGE_ID})

    def credits(self) -> httpx.Response:
        return self._get(f"/v1/hotkeys/{self.hotkey}/credits")

    def payment(self, reference: str) -> httpx.Response:
        return self._get(f"/v1/payments/{check_payment_ref(reference)}")
