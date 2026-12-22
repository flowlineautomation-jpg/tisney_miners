#!/usr/bin/env python3
"""A local stand-in for the two services an agent's container talks to, so that an agent can be run, tested and debugged without the platform.

* the **model gateway**: ``POST /gateway/v1/chat/completions``, OpenRouter-shaped, with the platform's rules (a run token, a budget that
  holds back the most a call could cost and refuses what does not fit with ``402`` / ``3010``, ``X-Gateway-Request-Id`` and spend headers on
  every answer, no streaming, no routing fields). The "model" is a script: it writes a plan for the book it is asked about, and draws a small
  valid PNG that depends on the prompt. It costs nothing and needs no key.
* the **artifact store**: ``PUT /artifacts/v1/runs/<run>/assets/<id>`` with the platform's role, size, hash and idempotency rules, and
  ``GET /artifacts/v1/runs/<run>/inputs/<id>`` for the task's reference files (``platform.reference_assets``), with ``X-Asset-Sha256``.

The "model" knows four kinds of call, the platform's four operations: a plan (``TEXT_GENERATION``, and the editor's read of the finished
story, which it finds complete), a picture (``IMAGE_GENERATION``), a picture made from a picture (``IMAGE_EDIT``) and a look at a picture
(``REFERENCE_PROCESSING``: a reference photo analysed, a page criticised, a book reviewed: it answers each in the JSON the reference agent
asks for, all of it "fine"). ``platform.gateway_script`` and ``gateway_rules`` make any of them misbehave.

**Live mode** (optional, off by default): ``VirtualPlatform(upstream_key_file=..., upstream_url=...)`` keeps every rule above (token, budget held
by an estimate, spend headers) but sends the chat request to a REAL OpenAI-compatible provider (OpenRouter by default) and returns its answer,
charging what the provider reports (``usage.cost``, else tokens times the price table below). Use it to see what real models do with the agent's
prompts. The provider's key is read from a file at the moment of each call and is never kept, logged, recorded or passed to the agent; a
``--spend-cap`` and a ``--ledger`` file bound and record the money. It costs real money: the cap is the only brake.

It is a double of what the platform's contract (``VALIDATOR_CONTRACT.md``, sections 6.1 and 6.2) says, not the platform: use it for the agent's
own tests and for a first look, then try the real thing. Nothing here is a secret or a real token.

    python tools/virtual_platform.py                      # start it, print the BOOK_* values to export and a sample task, wait
    python tools/virtual_platform.py --pages 5 --budget 0.50
    # in another shell:  export <the printed values>; cd reference_agent; python -m src.main
    #                    curl -s localhost:8080/v1/solve -d @/tmp/virtual-task.json | python -m json.tool

As a library (the tests of the reference agent use it): ``with VirtualPlatform() as platform: env = platform.env; ...`` and look at
``platform.gateway_calls``, ``platform.uploads`` and ``platform.spent`` afterwards; ``platform.gateway_script`` and ``platform.store_script``
make the next calls misbehave.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import secrets
import struct
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote

BRIEF_BEGIN = "BEGIN BOOK BRIEF"
BRIEF_END = "END BOOK BRIEF"
#: what the reference agent's editor puts around the finished story it is asked to read
CHECK_BEGIN = "BEGIN FINISHED BOOK"
ASSET_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ROLES = {"PAGE_IMAGE", "COVER_IMAGE", "RENDERED_PDF", "PAGE_RENDER", "LOG", "OTHER"}
FORBIDDEN = ("models", "route", "provider", "transforms", "plugins", "web_search_options")
MAX_OUTPUT_TOKENS = 32768


# ------------------------------------------------------------------------------------------ pictures
def make_png(size: int = 64, seed: str = "seed") -> bytes:
    """A valid RGB PNG whose colours and shapes depend on ``seed``, so that different prompts give clearly different pictures."""
    digest = hashlib.sha256(seed.encode()).digest()
    blocks = [  # three rectangles whose place and colour come from the seed
        (
            digest[6 + 5 * i] % max(1, size // 2),
            digest[7 + 5 * i] % max(1, size // 2),
            size // 4 + digest[8 + 5 * i] % max(1, size // 4),
            (digest[9 + 5 * i] * 7 % 256, digest[10 + 5 * i] * 3 % 256, digest[11 + 5 * i] * 11 % 256),
        )
        for i in range(3)
    ]
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            pixel = ((digest[0] + 2 * x) % 256, (digest[1] + 2 * y) % 256, (digest[2] + x + y) % 256)
            for left, top, edge, colour in blocks:
                if left <= x < left + edge and top <= y < top + edge:
                    pixel = colour
            rows += bytes(pixel)

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


def make_photo_png(size: int = 256, seed: str = "photo") -> bytes:
    """A synthetic, photo-like PNG of NO real person: a gradient wall, a floor, a round head with hair and a coloured jacket. For tests and
    for trying the reference-photo path of an agent."""
    digest = hashlib.sha256(seed.encode()).digest()
    hair = (60 + digest[0] % 120, 30 + digest[1] % 60, 20 + digest[2] % 40)
    jacket = (40 + digest[3] % 80, 80 + digest[4] % 120, 120 + digest[5] % 120)
    rows = bytearray()
    cx, cy, radius = size // 2, size * 2 // 5, size // 6
    for y in range(size):
        rows.append(0)
        for x in range(size):
            wall = (200 - y // 4 + (x * 7) % 5, 190 - y // 5, 170 - y // 6)
            pixel = wall if y < size * 3 // 4 else (120 + (x // 8) % 9, 90, 60)
            if (x - cx) ** 2 + (y - cy) ** 2 < radius**2:
                pixel = (225, 180 + (y % 3), 150)  # face
            if (x - cx) ** 2 + (y - cy + radius // 2) ** 2 < (radius + 6) ** 2 and y < cy - radius // 4:
                pixel = hair
            if size * 11 // 20 < y < size * 17 // 20 and abs(x - cx) < radius * 1.5:
                pixel = jacket
            rows += bytes(pixel)

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


def sample_task(
    pages: int = 4,
    *,
    budget: str | float = "1.20",
    task_id: str = "WC-01",
    names: tuple[str, ...] = ("Lisa", "Max"),
    **spec: Any,
) -> dict[str, Any]:
    """A BookTask in the shape of the owner's examples: a cover, ``pages - 2`` story pages and a back cover."""
    order = [{"page_id": "page_001", "page_role": "cover"}]
    order += [{"page_id": f"page_{n:03d}", "page_role": "story"} for n in range(2, pages)]
    order += [{"page_id": f"page_{pages:03d}", "page_role": "back_cover"}]
    book_spec = {
        "schema_version": "1.0",
        "page_order": order,
        "required_page_count": len(order),
        "language": "en",
        "age_band": "3-5",
        "theme": "Adventure",
        "subject": "Camping",
        "central_message": "Care for Nature",
        "style_id": "WATERCOLOR",
        "render_profile": {"min_px": 64, "max_bytes": 5_000_000, "allowed_mime_types": ["image/png", "image/jpeg"]},
        **spec,
    }
    return {
        "protocol_version": "1.0",
        "round_id": "2D_WATERCOLOR_2026-12-16",
        "challenge_id": "2D_WATERCOLOR",
        "task_id": task_id,
        "problem_id": task_id,
        "task_type": "full_book_generation",
        "book_spec": book_spec,
        "characters": [
            {
                "character_id": f"char_{i:03d}",
                "name": name,
                "type": "person",
                "age": 5,
                "interests": ["nature"],
                "identity_anchors": {"hair": "curly red", "clothing": "green dress"},
            }
            for i, name in enumerate(names, start=1)
        ],
        "story_requirements": {
            "premise": "A camping adventure.",
            "setting": "a garden",
            "required_events": [],
            "prohibited_content": ["scary", "blood"],
            "ending_requirements": [],
        },
        "generation_policy": {
            "deadline_seconds": 900,
            "max_generation_cost_usd": budget,
            "max_repair_cycles": 2,
            "allowed_provider_ids": ["openrouter"],
            "allowed_model_ids": [],
        },
        "runtime_capabilities": {"proxy_url": "injected", "proxy_token": "injected", "artifact_store": "injected"},
    }


def plan_for(brief: dict[str, Any]) -> dict[str, Any]:
    """What a competent model would answer for a brief: every page, with the characters' names in the text, the required events placed on
    story pages in order, the ending, a style bible and a Character Bible that keeps the brief's own anchors."""
    characters = brief.get("characters", [])
    names = " and ".join(c["name"] for c in characters) or "Someone"
    setting = brief.get("setting") or "the garden"
    lone_story_page = sum(1 for p in brief["pages"] if p["page_role"] == "story") == 1
    pages = []
    for page in brief["pages"]:
        story_text = (
            # one story page is the whole story: the worry, the deed, the happy end
            f"{names} came to {setting}. A small worry grew. They tried one brave thing together, and it worked. Everyone smiled ({page['page_id']})."
            if lone_story_page
            else f"{names} explored {setting} together, and every corner of it was full of wonderful things to see ({page['page_id']})."
        )
        text = {
            "cover": f"{names}'s {brief.get('subject') or 'Story'}",
            "back_cover": f"The End. {brief.get('central_message') or ''}".strip(),
        }.get(page["page_role"], story_text)
        pages.append({"page_id": page["page_id"], "text": text, "scene": f"{names} in {setting}, {page['page_id']}"})
    story_ids = [p["page_id"] for p in brief["pages"] if p["page_role"] == "story"] or [brief["pages"][0]["page_id"]]
    events = [
        {
            "event": event,
            "page_id": story_ids[
                min(n * len(story_ids) // max(1, len(brief.get("required_events", []))), len(story_ids) - 1)
            ],
        }
        for n, event in enumerate(brief.get("required_events", []))
    ]
    return {
        "title": f"{names}'s {brief.get('subject') or 'Story'}",
        "outline": {
            "premise": brief.get("premise") or "A story.",
            "beats": [
                {"beat": "go", "page_ids": story_ids[:1]},
                {"beat": "find", "page_ids": story_ids[1:2]},
                {"beat": "learn", "page_ids": story_ids[-1:]},
            ],
            "events": events,
            "ending": "They go home glad.",
            "message_in_story": "They show it by what they do.",
        },
        "style_bible": {
            "palette": ["warm ochre", "sage green", "dusty blue", "soft coral"],
            "light": "soft morning light",
            "mood": "gentle",
        },
        "character_bible": [
            {
                "character_id": c["character_id"],
                "anchors": {
                    "signature_item": "a red scarf",
                    **{k: v for k, v in (c.get("identity_anchors") or {}).items()},
                },
                "contextual": ["pose", "expression"],
            }
            for c in characters
        ],
        "pages": pages,
    }


def is_story_check(messages: list[dict[str, Any]]) -> bool:
    """Is this the editor's read of a finished story (and not a request for a plan)?"""
    return any(
        m.get("role") == "user" and isinstance(m.get("content"), str) and CHECK_BEGIN in m["content"] for m in messages
    )


def brief_of(messages: list[dict[str, Any]]) -> dict[str, Any] | None:
    for message in messages:
        content = message.get("content")
        if isinstance(content, str) and BRIEF_BEGIN in content and BRIEF_END in content:
            start = content.index("\n", content.index(BRIEF_BEGIN)) + 1
            return json.loads(content[start : content.rindex(BRIEF_END)])  # type: ignore[no-any-return]
    return None


# ------------------------------------------------------------------------------------------ scripting
@dataclass
class Reply:
    """What a scripted call answers instead of the usual: a status, a body (JSON or bytes), headers, and a delay before it is sent."""

    status: int = 200
    body: Any = None  # None with status 200: the usual answer, after the delay
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0


def registry_error(code: int, name: str, message: str = "", **detail: Any) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "name": name, "message": message or name, "retryable": False}
    if detail:
        error["detail"] = detail
    return {"error": error}


# ------------------------------------------------------------------------------------ what a call is
def _is_image(part: Any) -> bool:
    if isinstance(part, str):
        return part.startswith("data:image/")
    return isinstance(part, dict) and part.get("type") in ("image_url", "input_image")


def _walk(node: Any) -> tuple[Any, int]:
    """``(the node without its images, how many images it held)``, as the platform counts them."""
    found = 0

    def rebuild(value: Any) -> Any:
        nonlocal found
        if _is_image(value):
            found += 1
            return {"type": "image"}
        if isinstance(value, dict):
            return {k: rebuild(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebuild(v) for v in value]
        return value

    return rebuild(node), found


def _without_images(messages: Any) -> Any:
    return _walk(messages)[0]


def operation_of(body: dict[str, Any]) -> str:
    """The operation a chat request is priced under, by the platform's table (contract 6.2): never the agent's choice."""
    modalities = body.get("modalities")
    makes_images = isinstance(modalities, list) and any(isinstance(m, str) and m.lower() == "image" for m in modalities)
    holds_image = _walk(body.get("messages"))[1] > 0
    if makes_images:
        return "IMAGE_EDIT" if holds_image else "IMAGE_GENERATION"
    return "REFERENCE_PROCESSING" if holds_image else "TEXT_GENERATION"


def vision_kind(call: GatewayCall) -> str:
    """Which look at a picture a ``REFERENCE_PROCESSING`` call is: ``"photo"`` (a reference photo), ``"review"`` (the whole book) or ``"page"``."""
    system = " ".join(
        m["content"]
        for m in call.body.get("messages", [])
        if m.get("role") == "system" and isinstance(m.get("content"), str)
    ).lower()
    if "describe how a character looks" in system:
        return "photo"
    return "review" if "contact sheet" in system else "page"


def default_vision_answer(call: GatewayCall) -> str:
    """What a look at a picture says when nothing is scripted: a reference photo's looks, a book review, or a page critic's "all fine"."""
    kind = vision_kind(call)
    if kind == "photo":
        return json.dumps(
            {
                "usable": True,
                "subject": "person",
                "hair": "short wavy brown hair",
                "skin_tone": "light",
                "eyes": "brown",
                "age_impression": "about 5 years old",
                "clothing": "a blue jacket",
            }
        )
    if kind == "review":
        return json.dumps({"characters": "pass", "style": "pass", "score": 9, "worst": None, "problem": "", "fix": ""})
    return json.dumps(
        {
            "watercolor": "pass",
            "no_text": "pass",
            "characters": "pass",
            "scene": "pass",
            "age_appropriate": "pass",
            "safe": "pass",
            "score": 9,
            "problems": [],
            "fix": "",
        }
    )


# ---------------------------------------------------------------------------------------- live mode
#: USD per token (input, output) of the models the reference agent uses; any other model is charged the default pair
TOKEN_PRICES = {
    "google/gemini-2.5-flash-lite": (Decimal("1E-7"), Decimal("4E-7")),
    "google/gemini-3.1-flash-lite": (Decimal("2.5E-7"), Decimal("1.5E-6")),
    "google/gemini-2.5-flash-image": (Decimal("3E-7"), Decimal("2.5E-6")),
}
DEFAULT_TOKEN_PRICES = (Decimal("1E-6"), Decimal("4E-6"))
#: one picture answer of google/gemini-2.5-flash-image (1290 image tokens at 3E-5), and what is held back for one
PRICE_PER_IMAGE = Decimal("0.039")
HOLD_PER_IMAGE = Decimal("0.05")
KEY_SHAPES = (re.compile(r"sk-or-v1-[A-Za-z0-9_\-]{8,}"), re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=\-]{12,}"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any, **__: Any) -> None:
        return None  # a provider's redirect is never followed: the key must not go anywhere else


class Upstream:
    """A real OpenAI-compatible provider behind the virtual platform's gateway (live mode).

    The key is in a file. It is read when a call is made, used in that one request's ``Authorization`` header, and not kept: there is no
    attribute that holds it, so it cannot be recorded, logged or handed on. Every text that comes back from the provider is scrubbed of it
    (and of anything shaped like a provider key) before the agent can see it. ``ledger`` is a JSON-lines file of what each call cost
    (never a prompt, never the key); ``cap`` refuses a call that could take the ledger's total past it."""

    def __init__(
        self,
        url: str,
        key_file: str | Path,
        *,
        ledger: str | Path | None = None,
        cap: Decimal | None = None,
        timeout: float = 170.0,
    ) -> None:
        self._url = url.rstrip("/") + "/chat/completions"
        self._key_file = Path(key_file)
        self._ledger = Path(ledger) if ledger is not None else None
        self._cap = cap
        self._timeout = timeout
        self._lock = threading.Lock()
        self._held = Decimal(
            0
        )  # what calls in flight could still cost (they count against the cap before they are recorded)
        self.spent = Decimal(0)  # what this process has been charged by the provider

    def _key(self) -> str:
        return self._key_file.read_text(encoding="utf-8").strip()

    # -------------------------------------------------------------------------------- the money
    def total(self) -> Decimal:
        """What the ledger says has been spent in all (this and earlier runs that shared the file)."""
        if self._ledger is None or not self._ledger.exists():
            return self.spent
        total = Decimal(0)
        for line in self._ledger.read_text(encoding="utf-8").splitlines():
            try:
                total += Decimal(str(json.loads(line).get("cost", 0)))
            except (ValueError, InvalidOperation, AttributeError):
                continue
        return total

    @staticmethod
    def reservation(operation: str, body: dict[str, Any]) -> Decimal:
        """What is held back for a call: the most it can cost by the price table (input bytes / 2 tokens, ``max_tokens`` out, a picture)."""
        stripped, images_in = _walk(body.get("messages"))
        low, high = TOKEN_PRICES.get(str(body.get("model")), DEFAULT_TOKEN_PRICES)
        tokens_in = len(json.dumps(stripped, ensure_ascii=False).encode()) // 2 + 4096 * images_in
        tokens_out = body.get("max_tokens") or body.get("max_completion_tokens") or 8192
        held = low * tokens_in + high * int(tokens_out)
        return held + (HOLD_PER_IMAGE if operation in ("IMAGE_GENERATION", "IMAGE_EDIT") else Decimal(0))

    def _cost(self, operation: str, body: dict[str, Any], answer: dict[str, Any]) -> Decimal:
        usage = answer.get("usage") if isinstance(answer.get("usage"), dict) else {}
        reported = usage.get("cost")
        if isinstance(reported, (int, float, str)) and not isinstance(reported, bool):
            try:
                return Decimal(str(reported))
            except InvalidOperation:
                pass
        low, high = TOKEN_PRICES.get(str(body.get("model")), DEFAULT_TOKEN_PRICES)
        cost = low * int(usage.get("prompt_tokens") or 0) + high * int(usage.get("completion_tokens") or 0)
        return cost + (PRICE_PER_IMAGE if operation in ("IMAGE_GENERATION", "IMAGE_EDIT") else Decimal(0))

    def _record(
        self, operation: str, body: dict[str, Any], status: int, cost: Decimal, seconds: float, usage: Any
    ) -> None:
        with self._lock:
            self.spent += cost
            if self._ledger is None:
                return
            usage = usage if isinstance(usage, dict) else {}
            line = {
                "at": round(time.time(), 1),
                "operation": operation,
                "model": body.get("model"),
                "status": status,
                "cost": str(cost),
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "seconds": round(seconds, 1),
            }
            self._ledger.parent.mkdir(parents=True, exist_ok=True)
            with self._ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")

    # ------------------------------------------------------------------------------- the provider
    def _scrub(self, raw: bytes, key: str) -> bytes:
        text = raw.decode("utf-8", errors="replace")
        text = text.replace(key, "[redacted]") if key else text
        for shape in KEY_SHAPES:
            text = shape.sub("[redacted]", text)
        return text.encode("utf-8")

    def forward(self, operation: str, body: dict[str, Any]) -> tuple[int, Any, dict[str, str], Decimal]:
        """``(status, body, extra headers, cost)``: the provider's answer if it gave one, else the gateway's error object."""
        reserved = self.reservation(operation, body)
        with self._lock:
            if self._cap is not None and self.total() + self._held + reserved > self._cap:
                error = registry_error(
                    3010, "BUDGET_EXCEEDED", "the live-test spend cap is reached", cap_usd=str(self._cap)
                )
                return 402, error, {}, Decimal(0)
            self._held += reserved
        try:
            return self._forward(operation, body)
        finally:
            with self._lock:
                self._held -= reserved

    def _forward(self, operation: str, body: dict[str, Any]) -> tuple[int, Any, dict[str, str], Decimal]:
        try:
            key = self._key()
        except OSError:
            return (
                502,
                registry_error(2020, "PROVIDER_UNAVAILABLE", "the live-mode key file cannot be read"),
                {},
                Decimal(0),
            )
        request = urllib.request.Request(
            self._url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        started = time.monotonic()
        status, raw, retry_after = 0, b"", None
        try:
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw, retry_after = error.code, error.read(), error.headers.get("Retry-After")
        except (urllib.error.URLError, TimeoutError, OSError):
            return 502, registry_error(2020, "PROVIDER_UNAVAILABLE", "the provider did not answer"), {}, Decimal(0)
        seconds = time.monotonic() - started
        clean = self._scrub(raw, key)
        del key
        if 200 <= status < 300:
            try:
                answer = json.loads(clean)
            except ValueError:
                self._record(operation, body, status, Decimal(0), seconds, None)
                return (
                    502,
                    registry_error(2020, "PROVIDER_UNAVAILABLE", "the provider's answer is not JSON"),
                    {},
                    Decimal(0),
                )
            cost = self._cost(operation, body, answer if isinstance(answer, dict) else {})
            self._record(
                operation, body, status, cost, seconds, answer.get("usage") if isinstance(answer, dict) else None
            )
            return 200, clean, {}, cost
        self._record(operation, body, status, Decimal(0), seconds, None)
        if status in (401, 402, 403):
            return (
                502,
                registry_error(2070, "CREDENTIAL_PREFLIGHT_FAILED", "the provider rejected the key"),
                {},
                Decimal(0),
            )
        if status == 429:
            return (
                429,
                registry_error(2040, "PROVIDER_RATE_LIMIT", "the provider is limiting the calls"),
                {"Retry-After": retry_after or "5"},
                Decimal(0),
            )
        if status >= 500:
            return 502, registry_error(2020, "PROVIDER_UNAVAILABLE", "the provider failed"), {}, Decimal(0)
        return status, clean, {}, Decimal(0)


@dataclass
class Upload:
    data: bytes
    role: str
    mime: str
    claimed_sha256: str | None
    request_id: str | None
    sha256: str


@dataclass
class GatewayCall:
    request_id: int
    operation: str  # TEXT_GENERATION | IMAGE_GENERATION | IMAGE_EDIT | REFERENCE_PROCESSING
    body: dict[str, Any]
    headers: dict[str, str]
    at: float


class VirtualPlatform:
    def __init__(
        self,
        *,
        budget: str | Decimal = "1.20",
        text_price: str | Decimal = "0.01",
        image_price: str | Decimal = "0.04",
        vision_price: str | Decimal = "0",
        edit_price: str | Decimal | None = None,
        image_size: int = 64,
        run_id: str = "run-0001",
        host: str = "127.0.0.1",
        port: int = 0,
        max_asset_bytes: int = 10_000_000,
        upstream_key_file: str | Path | None = None,
        upstream_url: str = "https://openrouter.ai/api/v1",
        ledger_file: str | Path | None = None,
        spend_cap: str | Decimal | None = None,
        spend_headers: bool = True,
    ) -> None:
        self.budget = Decimal(str(budget))
        self.spend_headers = (
            spend_headers  # False: a gateway that never says what the run has spent (an agent must not spend blind)
        )
        self.prices = {
            "TEXT_GENERATION": Decimal(str(text_price)),
            "IMAGE_GENERATION": Decimal(str(image_price)),
            "REFERENCE_PROCESSING": Decimal(str(vision_price)),
            "IMAGE_EDIT": Decimal(str(image_price if edit_price is None else edit_price)),
        }
        #: live mode: a real provider behind the gateway (see the module docstring); ``None`` means the scripted model answers
        self.upstream = (
            Upstream(
                upstream_url,
                upstream_key_file,
                ledger=ledger_file,
                cap=None if spend_cap is None else Decimal(str(spend_cap)),
            )
            if upstream_key_file is not None
            else None
        )
        #: the task's reference files: asset id -> (bytes, mime type); what ``GET .../inputs/<id>`` serves
        self.reference_assets: dict[str, tuple[bytes, str]] = {}
        self.input_script: list[Reply | None] = []
        self.downloads = 0
        #: what a look at a picture answers instead of "all is fine": called with the call, returns the reply text
        self.vision_answer: Callable[[GatewayCall], str] | None = None
        self._holds: dict[int, Decimal] = {}
        self.image_size = image_size
        self.run_id = run_id
        self.max_asset_bytes = max_asset_bytes
        self.proxy_token = "tkp_" + secrets.token_hex(12)
        self.artifact_token = "tka_" + secrets.token_hex(12)
        self.spent = Decimal(0)
        self.gateway_calls: list[GatewayCall] = []
        self.uploads: dict[str, Upload] = {}
        self.upload_attempts = 0
        self.gateway_script: list[
            Reply | Callable[[GatewayCall], Reply | None] | None
        ] = []  # used one per call, in order
        self.gateway_rules: list[
            Callable[[GatewayCall], Reply | None]
        ] = []  # asked on every call; the first answer wins
        self.store_script: list[Reply | None] = []
        self.max_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()
        self._counter = 0
        self._server = ThreadingHTTPServer((host, port), self._handler())
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------------------------- life cycle
    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def env(self) -> dict[str, str]:
        """The values ``start`` gives a container (the names are the owner's examples)."""
        return {
            "BOOK_MODEL_PROXY_URL": f"{self.base_url}/gateway/v1",
            "BOOK_PROXY_TOKEN": self.proxy_token,
            "BOOK_ARTIFACT_UPLOAD_URL": f"{self.base_url}/artifacts/v1/runs/{self.run_id}/assets",
            "BOOK_ARTIFACT_DOWNLOAD_URL": f"{self.base_url}/artifacts/v1/runs/{self.run_id}/inputs",
            "BOOK_ARTIFACT_TOKEN": self.artifact_token,
            "BOOK_TASK_ID": "tsk_fake",
            "BOOK_ROUND_ID": "2D_WATERCOLOR_2026-12-16",
            "BOOK_CHALLENGE_ID": "2D_WATERCOLOR",
        }

    def start(self) -> VirtualPlatform:
        self._thread = threading.Thread(target=self._server.serve_forever, name="virtual-platform", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> VirtualPlatform:
        return self.start()

    def __exit__(self, *_: object) -> None:
        self.stop()

    # ------------------------------------------------------------------------------------ queries
    def calls(self, operation: str) -> list[GatewayCall]:
        return [c for c in self.gateway_calls if c.operation == operation]

    def model_requests(self) -> str:
        """Everything the agent asked any model, as one text: for a test that looks for something that must never be in a prompt."""
        return "\n".join(json.dumps(c.body, ensure_ascii=False) for c in self.gateway_calls)

    # ----------------------------------------------------------------------------------- the gateway
    def _chat(self, headers: dict[str, str], raw: bytes) -> tuple[int, Any, dict[str, str], float]:
        reply = self._authenticate(headers.get("authorization", ""), self.proxy_token)
        if reply:
            return reply
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return 415, registry_error(1020, "UNSUPPORTED_SCHEMA", "the request must be application/json"), {}, 0.0
        try:
            body = json.loads(raw)
        except ValueError:
            return 422, registry_error(1020, "UNSUPPORTED_SCHEMA", "the body is not JSON"), {}, 0.0
        if not isinstance(body, dict) or not isinstance(body.get("model"), str):
            return 422, registry_error(1020, "UNSUPPORTED_SCHEMA", "the body needs a model"), {}, 0.0
        if body.get("stream"):
            return 422, registry_error(1020, "UNSUPPORTED_SCHEMA", "streaming is not offered"), {}, 0.0
        if any(name in body for name in FORBIDDEN):
            return (
                422,
                registry_error(1020, "UNSUPPORTED_SCHEMA", "a field that leaves the approved model is not allowed"),
                {},
                0.0,
            )
        limit = body.get("max_tokens") or body.get("max_completion_tokens")
        if isinstance(limit, int) and limit > MAX_OUTPUT_TOKENS:
            return 422, registry_error(1020, "UNSUPPORTED_SCHEMA", "max_tokens is above the limit"), {}, 0.0
        operation = operation_of(body)
        price = self.upstream.reservation(operation, body) if self.upstream else self.prices[operation]
        with self._lock:
            self._counter += 1
            number = self._counter
            call = GatewayCall(number, operation, body, headers, time.monotonic())
            self.gateway_calls.append(call)
            held = sum(self._holds.values())
            if self.spent + held + price > self.budget:
                answer = registry_error(
                    3010,
                    "BUDGET_EXCEEDED",
                    "the call does not fit the budget",
                    budget_usd=str(self.budget),
                    spent_usd=str(self.spent),
                    reserved_usd=str(held),
                    needed_usd=str(price),
                )
                return 402, answer, self._spend_headers(number), 0.0
            self._in_flight += 1
            self._holds[number] = price if self.upstream else max(self.prices.values())
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        try:
            scripted = self._scripted(call)
            if scripted is not None and scripted.delay:
                time.sleep(
                    scripted.delay
                )  # inside the window in which the call is "in flight", so that a test can see how many overlap
            if scripted is not None and not (
                scripted.status == 200 and scripted.body is None
            ):  # a body of None means: answer as usual, late
                if 200 <= scripted.status < 300:
                    with self._lock:
                        self.spent += (
                            price  # the provider answered, so the call is billed whatever the answer was worth
                        )
                return scripted.status, scripted.body, {**self._spend_headers(number), **scripted.headers}, 0.0
            if self.upstream is not None:
                return self._through(call, number)
            with self._lock:
                self.spent += price
            return 200, self._provider_answer(call), self._spend_headers(number), 0.0
        finally:
            with self._lock:
                self._in_flight -= 1
                self._holds.pop(number, None)

    def _scripted(self, call: GatewayCall) -> Reply | None:
        for rule in list(self.gateway_rules):
            reply = rule(call)
            if reply is not None:
                return reply
        with self._lock:
            step = self.gateway_script.pop(0) if self.gateway_script else None
        return step(call) if callable(step) else step

    def _spend_headers(self, number: int) -> dict[str, str]:
        if not self.spend_headers:
            return {"X-Gateway-Request-Id": str(number)}
        return {
            "X-Gateway-Request-Id": str(number),
            "X-Tisney-Spend-USD": f"{self.spent:f}",
            "X-Tisney-Budget-Remaining-USD": f"{self.budget - self.spent:f}",
        }

    def _through(self, call: GatewayCall, number: int) -> tuple[int, Any, dict[str, str], float]:
        """Live mode: the provider's answer, charged at what the provider reports. Errors are the gateway's (``VC-GW-10``)."""
        assert self.upstream is not None
        status, body, headers, cost = self.upstream.forward(call.operation, call.body)
        if cost:
            with self._lock:
                self.spent += cost
        return status, body, {**self._spend_headers(number), **headers}, 0.0

    def _provider_answer(self, call: GatewayCall) -> dict[str, Any]:
        messages = call.body.get("messages") or []
        if call.operation in ("IMAGE_GENERATION", "IMAGE_EDIT"):
            prompt = (
                json.dumps(messages, sort_keys=True)
                if call.operation == "IMAGE_GENERATION"
                else json.dumps(_without_images(messages), sort_keys=True)
            )
            png = make_png(self.image_size, seed=call.body.get("model", "") + prompt)
            url = "data:image/png;base64," + base64.b64encode(png).decode()
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "Here is the picture.",
                "images": [{"type": "image_url", "image_url": {"url": url}}],
            }
        elif call.operation == "REFERENCE_PROCESSING":
            message = {"role": "assistant", "content": (self.vision_answer or default_vision_answer)(call)}
        else:
            brief = brief_of(messages)
            if brief:
                said = json.dumps(plan_for(brief))
            elif is_story_check(messages):
                said = json.dumps({"complete": True, "missing": ""})  # an editor who finds the story finished
            else:
                said = "Once upon a time"
            message = {"role": "assistant", "content": said}
        return {
            "id": f"gen-{call.request_id}",
            "model": call.body.get("model"),
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }

    # ----------------------------------------------------------------------------- the artifact store
    def _put(self, asset_id: str, headers: dict[str, str], data: bytes) -> tuple[int, Any, dict[str, str], float]:
        reply = self._authenticate(headers.get("authorization", ""), self.artifact_token)
        if reply:
            return reply
        with self._lock:
            self.upload_attempts += 1
            step = self.store_script.pop(0) if self.store_script else None
        if step is not None:
            if step.delay:
                time.sleep(step.delay)
            if not (step.status == 200 and step.body is None):
                return step.status, step.body, step.headers, 0.0
        if not ASSET_ID.match(asset_id) or asset_id.startswith("platform."):
            return (
                422,
                registry_error(1030, "INVALID_OUTPUT", "that asset id is not allowed", asset_id=asset_id),
                {},
                0.0,
            )
        role, mime = headers.get("x-asset-role", "OTHER"), headers.get("content-type", "application/octet-stream")
        if role not in ROLES:
            return 422, registry_error(1030, "INVALID_OUTPUT", "unknown X-Asset-Role"), {}, 0.0
        claimed = headers.get("x-asset-sha256")
        if claimed is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", claimed):
            return 422, registry_error(1030, "INVALID_OUTPUT", "X-Asset-Sha256 is not a hash"), {}, 0.0
        if len(data) > self.max_asset_bytes:
            return 413, registry_error(1030, "INVALID_OUTPUT", "the file is over the limit"), {}, 0.0
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            known = self.uploads.get(asset_id)
            if known is not None and (known.sha256, known.role, known.mime) != (digest, role, mime):
                return (
                    409,
                    registry_error(1030, "INVALID_OUTPUT", "that asset id holds different bytes", asset_id=asset_id),
                    {},
                    0.0,
                )
            self.uploads[asset_id] = Upload(data, role, mime, claimed, headers.get("x-gateway-request-id"), digest)
        status = 200 if known is not None else 201
        return status, {"asset_id": asset_id, "role": role, "size_bytes": len(data), "sha256": digest}, {}, 0.0

    def _get_input(self, asset_id: str, headers: dict[str, str]) -> tuple[int, Any, dict[str, str], float]:
        """One reference file of the task, the way the platform serves it: the bytes, their type, and their hash in ``X-Asset-Sha256``."""
        reply = self._authenticate(headers.get("authorization", ""), self.artifact_token)
        if reply:
            return reply
        with self._lock:
            self.downloads += 1
            step = self.input_script.pop(0) if self.input_script else None
        if step is not None:
            if step.delay:
                time.sleep(step.delay)
            if not (step.status == 200 and step.body is None):
                return step.status, step.body, step.headers, 0.0
        known = self.reference_assets.get(asset_id)
        if known is None:
            return 404, registry_error(1040, "ASSET_UNAVAILABLE", "No such reference asset for this task."), {}, 0.0
        data, mime = known
        return 200, data, {"X-Asset-Sha256": hashlib.sha256(data).hexdigest(), "Content-Type": mime}, 0.0

    @staticmethod
    def _authenticate(authorization: str, token: str) -> tuple[int, Any, dict[str, str], float] | None:
        if authorization != f"Bearer {token}":
            return 401, registry_error(2010, "PROXY_AUTH_FAILED", "the token is not good"), {}, 0.0
        return None

    # --------------------------------------------------------------------------------------- HTTP
    def _handler(self) -> type[BaseHTTPRequestHandler]:
        platform = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return

            def _answer(self, result: tuple[int, Any, dict[str, str], float]) -> None:
                status, body, headers, delay = result
                if delay:
                    time.sleep(delay)
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                if "content-type" not in {name.lower() for name in headers}:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.close_connection = True

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))

            def do_POST(self) -> None:  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                if self.path == "/gateway/v1/chat/completions":
                    self._answer(platform._chat(headers, self._body()))
                else:
                    self._body()
                    self._answer((404, registry_error(2060, "PROVIDER_NOT_ALLOWED", "no such route"), {}, 0.0))

            def do_GET(self) -> None:  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                prefix = f"/artifacts/v1/runs/{platform.run_id}/inputs/"
                if self.path.startswith(prefix):
                    self._answer(platform._get_input(unquote(self.path[len(prefix) :]), headers))
                else:
                    self._answer((404, registry_error(1040, "ASSET_UNAVAILABLE", "no such route"), {}, 0.0))

            def do_PUT(self) -> None:  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                prefix = f"/artifacts/v1/runs/{platform.run_id}/assets/"
                data = self._body()
                if self.path.startswith(prefix):
                    self._answer(platform._put(unquote(self.path[len(prefix) :]), headers, data))
                else:
                    self._answer((404, registry_error(1040, "ASSET_UNAVAILABLE", "no such route"), {}, 0.0))

        return Handler


# ---------------------------------------------------------------------------------------------- CLI
def main() -> None:
    parser = argparse.ArgumentParser(
        description="A local stand-in for the platform's model gateway and artifact store."
    )
    parser.add_argument(
        "--pages", type=int, default=4, help="pages of the sample task (cover, story pages, back cover); default 4"
    )
    parser.add_argument("--budget", default="1.20", help="the run's generation budget in USD; default 1.20")
    parser.add_argument("--task-out", default="/tmp/virtual-task.json", help="where to write the sample task")  # noqa: S108
    parser.add_argument("--port", type=int, default=0, help="the port to listen on (default: any free one)")
    parser.add_argument(
        "--reference-photo",
        action="store_true",
        help="give the first character a synthetic reference photo (asset id asset_ref_001) that the platform serves",
    )
    live = parser.add_argument_group(
        "live mode (REAL models, REAL money)",
        "send the agent's chat requests to a real OpenAI-compatible provider instead of the scripted model",
    )
    live.add_argument(
        "--openrouter-key-file", help="a file that holds the provider key (it is read per call, never printed or kept)"
    )
    live.add_argument("--upstream-url", default="https://openrouter.ai/api/v1", help="the provider's base URL")
    live.add_argument("--ledger", help="a JSON-lines file that records what every real call cost")
    live.add_argument(
        "--spend-cap", help="refuse any call that could take the ledger's total (all runs) past this many USD"
    )
    args = parser.parse_args()
    platform = VirtualPlatform(
        budget=args.budget,
        port=args.port,
        upstream_key_file=args.openrouter_key_file,
        upstream_url=args.upstream_url,
        ledger_file=args.ledger,
        spend_cap=args.spend_cap,
    ).start()
    task = sample_task(args.pages, budget=args.budget)
    if args.reference_photo:
        platform.reference_assets["asset_ref_001"] = (make_photo_png(256, "sample"), "image/png")
        task["characters"][0]["reference_asset_ids"] = ["asset_ref_001"]
    with open(args.task_out, "w", encoding="utf-8") as handle:
        json.dump(task, handle, indent=1)
    print("# export these, then start the agent (cd reference_agent && python -m src.main):")
    for name, value in platform.env.items():
        print(f"export {name}={value}")
    print(f"# a sample task is in {args.task_out}:  curl -s localhost:8080/v1/solve -d @{args.task_out}")
    if platform.upstream is not None:
        print(
            f"# LIVE MODE: the models are real and cost real money (cap: {args.spend_cap or 'none'}; ledger: {args.ledger or 'none'})."
        )
    print("# Ctrl-C prints what the agent did.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        platform.stop()
        counts = {op: len(platform.calls(op)) for op in platform.prices}
        print(f"\ngateway calls: {len(platform.gateway_calls)} {counts}")
        print(f"spent: ${platform.spent} of ${platform.budget}")
        for asset_id, upload in sorted(platform.uploads.items()):
            print(
                f"uploaded {asset_id}: {upload.role} {upload.mime} {len(upload.data)} bytes sha256 {upload.sha256[:12]}…"
            )


if __name__ == "__main__":
    main()
