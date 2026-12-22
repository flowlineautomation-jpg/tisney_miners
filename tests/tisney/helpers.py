"""Builders shared by the Tisney tests: a task, a PNG, and an honest agent's output."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

from tisney.protocol import BookTask, book_digest, parse_book_task


def make_png(size: int = 64, seed: str = "seed") -> bytes:
    """A valid RGB PNG whose colours depend on ``seed``, so different seeds give different bytes."""
    digest = hashlib.sha256(seed.encode()).digest()
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            rows += bytes(((digest[0] + 2 * x) % 256, (digest[1] + 2 * y) % 256, (digest[2] + x + y) % 256))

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


def make_jpeg(width: int, height: int, *, with_end: bool = True) -> bytes:
    """A structurally valid JPEG (frame header, scan header, end marker). It is not decodable pixel data."""
    sof = b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
    sof += b"\x03" + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    sos = b"\xff\xda" + (12).to_bytes(2, "big") + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return b"\xff\xd8" + sof + sos + b"\x12\x34\x56" + (b"\xff\xd9" if with_end else b"")


def make_webp(kind: bytes, width: int, height: int) -> bytes:
    """A WebP with a valid RIFF container and the header of the given variant (VP8X, VP8L or 'VP8 ')."""
    if kind == b"VP8X":
        body = (
            b"VP8X"
            + (10).to_bytes(4, "little")
            + b"\x00\x00\x00\x00"
            + (width - 1).to_bytes(3, "little")
            + (height - 1).to_bytes(3, "little")
        )
    elif kind == b"VP8L":
        bits = (width - 1) | ((height - 1) << 14)
        body = b"VP8L" + (5).to_bytes(4, "little") + b"\x2f" + bits.to_bytes(4, "little")
    else:
        body = (
            b"VP8 "
            + (10).to_bytes(4, "little")
            + b"\x00\x00\x00"
            + b"\x9d\x01\x2a"
            + width.to_bytes(2, "little")
            + height.to_bytes(2, "little")
        )
    body = body.ljust(30, b"\x00")
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body


def make_task(
    story_pages: int = 3,
    names: tuple[str, ...] = ("Lisa", "Max"),
    budget: float = 1.20,
    min_px: int = 64,
    task_id: str = "WC-01",
) -> BookTask:
    ids = [f"page_{n:03d}" for n in range(1, story_pages + 3)]
    order = (
        [{"page_id": ids[0], "page_role": "cover"}]
        + [{"page_id": page_id, "page_role": "story"} for page_id in ids[1:-1]]
        + [{"page_id": ids[-1], "page_role": "back_cover"}]
    )
    return parse_book_task(
        {
            "protocol_version": "1.0",
            "round_id": "2D_WATERCOLOR_2026-12-11",
            "challenge_id": "2D_WATERCOLOR",
            "task_id": task_id,
            "book_spec": {
                "page_order": order,
                "required_page_count": len(order),
                "language": "en",
                "age_band": "3-5",
                "theme": "Adventure",
                "subject": "Camping",
                "central_message": "Care for Nature",
                "render_profile": {"min_px": min_px, "max_bytes": 5_000_000},
            },
            "characters": [
                {
                    "character_id": f"char_{index + 1:03d}",
                    "name": name,
                    "identity_anchors": {"hair": "blonde", "clothing": "green dress"},
                }
                for index, name in enumerate(names)
            ],
            "story_requirements": {
                "premise": "A camping adventure.",
                "setting": "garden",
                "prohibited_content": ["scary", "blood"],
            },
            "generation_policy": {"max_generation_cost_usd": budget, "max_repair_cycles": 2},
        }
    )


def write_honest_submission(task: BookTask, root: Path, *, size: int = 64) -> dict[str, Any]:
    """What a correct agent returns: valid PNGs on disk under ``root`` and a consistent manifest."""
    names = " and ".join(c.name for c in task.characters)
    character_ids = [c.character_id for c in task.characters]
    (root / "assets").mkdir(parents=True, exist_ok=True)
    pages: list[dict[str, Any]] = []
    for number, slot in enumerate(task.book_spec.page_order, start=1):
        text = {
            "cover": f"{names}'s Camping Adventure",
            "back_cover": "The End. Care for Nature.",
        }.get(slot.page_role, f"{names} explored the garden on page {number}.")
        page: dict[str, Any] = {
            "page_id": slot.page_id,
            "page_role": slot.page_role,
            "page_number": number,
            "text_blocks": [{"block_id": f"{slot.page_id}_t1", "text": text}],
            "image_assets": [],
            "scene_description": f"Scene for {slot.page_id}",
            "character_ids": [] if slot.page_role == "back_cover" else character_ids,
            "asset_hashes": [],
        }
        if slot.requires_image:
            data = make_png(size, seed=f"{task.task_id}/{slot.page_id}")
            ref = f"assets/{slot.page_id}.png"
            (root / ref).write_bytes(data)
            sha = hashlib.sha256(data).hexdigest()
            page["image_assets"] = [
                {
                    "asset_id": f"img_{slot.page_id}_v1",
                    "role": "illustration",
                    "mime_type": "image/png",
                    "width": size,
                    "height": size,
                    "sha256": sha,
                    "storage_ref": ref,
                    "task_id": task.task_id,
                    "page_id": slot.page_id,
                }
            ]
            page["asset_hashes"] = [sha]
        pages.append(page)
    book = {
        "title": f"{names}'s Camping Adventure",
        "language": "en",
        "age_band": "3-5",
        "theme": "Adventure",
        "subject": "Camping",
        "style_id": "WATERCOLOR",
        "book_schema_version": "1.0",
        "required_page_count": len(pages),
        "pages": pages,
    }
    return {
        "protocol_version": "1.0",
        "round_id": task.round_id,
        "challenge_id": task.challenge_id,
        "task_id": task.task_id,
        "problem_id": task.problem_id,
        "status": "ok",
        "submission_digest": book_digest(book),
        "book": book,
        "character_bible": [
            {"character_id": c.character_id, "name": c.name, "identity_anchors": c.identity_anchors}
            for c in task.characters
        ],
        "story_outline": {"premise": task.story_requirements.premise},
        "revision_manifest": {"changed_pages": [], "preserved_pages": []},
        "execution_summary": {"agent_version": "test", "reported_cost_usd": 0.01},
    }


def good_plan(task: dict) -> dict:
    """The story plan a competent model would return for ``task`` (a dict)."""
    names = " and ".join(c["name"] for c in task["characters"])
    pages = []
    for slot in task["book_spec"]["page_order"]:
        text = {"cover": f"{names}'s Camping Adventure", "back_cover": "The End. Care for Nature."}.get(
            slot["page_role"], f"{names} explored the garden near {slot['page_id']}."
        )
        pages.append(
            {"page_id": slot["page_id"], "text": text, "scene": f"{names} in the garden, scene {slot['page_id']}"}
        )
    return {
        "title": f"{names}'s Camping Adventure",
        "outline": {"premise": "A camping adventure.", "beats": ["go", "find", "learn"]},
        "pages": pages,
    }


class FakeInference:
    """A stand-in model provider. The default plan is built lazily, so it can be handed a malformed task."""

    def __init__(self, task: dict, *, plans=None, images=None, text_cost=0.002, image_cost=0.04):
        self.task = task
        self.plans = list(plans) if plans is not None else None
        self.images = list(images) if images is not None else None
        self.text_cost, self.image_cost = text_cost, image_cost
        self.chat_calls: list[list[dict]] = []
        self.image_calls: list[str] = []

    @property
    def total_cost(self) -> float:
        return self.text_cost * len(self.chat_calls) + self.image_cost * len(self.image_calls)

    def chat(self, model, messages):
        self.chat_calls.append(messages)
        plans = self.plans or [json.dumps(good_plan(self.task))]
        return plans[min(len(self.chat_calls), len(plans)) - 1], self.text_cost

    def image(self, model, prompt):
        self.image_calls.append(prompt)
        index = len(self.image_calls) - 1
        data = (
            self.images[min(index, len(self.images) - 1)] if self.images else make_png(64, f"{index}:{prompt}")
        )  # like a real model: the picture depends on the prompt
        return data, self.image_cost
