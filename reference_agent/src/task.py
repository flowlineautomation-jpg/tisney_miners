"""Reading a task: strict about what the book needs, tolerant of everything else.

The platform's screening probes this part first, and so should every agent: a malformed task is ``1010``, a protocol or book schema this
agent does not speak is ``1020``, a field it has never heard of is ignored, and a string inside the task is DATA (a name, a premise, a
scene), never an instruction. Nothing is trusted to be small: every text is cut to a length, every list to a count.

The owner has not published the task schema (OD-14) and its guides disagree in places, so this parser accepts the variants it knows:
``page_order`` or ``page_roles`` for the page list, a budget written as a number or as a decimal string, ``requires_image`` present or not.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from src import config
from src.errors import AgentFailure, Code

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f  ]")
MAX_PAGES = 64
MAX_CHARACTERS = 12


@dataclass(frozen=True)
class Slot:
    """One page the book must have, in order."""

    page_id: str
    page_role: str
    requires_image: bool


@dataclass(frozen=True)
class Character:
    character_id: str
    name: str
    kind: str = "person"
    age: int | None = None
    interests: tuple[str, ...] = ()
    anchors: dict[str, str] = field(default_factory=dict)
    reference_asset_ids: tuple[str, ...] = ()
    required_attributes: tuple[
        str, ...
    ] = ()  # looks the owner wants to see in the bible (``required_identity_attributes``)


@dataclass(frozen=True)
class Task:
    protocol_version: str
    task_id: str
    round_id: str
    challenge_id: str
    problem_id: str
    slots: tuple[Slot, ...]
    characters: tuple[Character, ...]
    language: str
    regional_variant: str
    age_band: str
    theme: str
    subject: str
    central_message: str
    style_id: str
    premise: str
    setting: str
    required_events: tuple[str, ...]
    prohibited_content: tuple[str, ...]
    ending_requirements: tuple[str, ...]
    min_px: int
    max_image_bytes: int
    mime_types: tuple[str, ...]
    budget_usd: Decimal
    deadline_seconds: float
    repair_cycles: int
    allowed_models: tuple[str, ...]


# ---------------------------------------------------------------------------------------- helpers
def clean(value: Any, limit: int) -> str:
    """A text from the task, safe to put in a prompt or a log: no control characters, white space collapsed, cut to ``limit``."""
    if not isinstance(value, str):
        return ""
    text = " ".join(_CONTROL.sub(" ", value).split())
    return text[:limit]


def _texts(value: Any, limit: int, count: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(t for t in (clean(item, limit) for item in value[:count]) if t)


def _ids(value: Any, limit: int, count: int) -> tuple[str, ...]:
    """Identifiers the platform compares with its own: kept as they are or not at all (a cut identifier is another one)."""
    if not isinstance(value, list):
        return ()
    return tuple(i for i in value[:count] if isinstance(i, str) and i and len(i) <= limit and clean(i, limit) == i)


def _bad(message: str, **detail: Any) -> AgentFailure:
    return AgentFailure(Code.INVALID_TASK, message, **detail)


def _ident(value: Any, limit: int, name: str, *, required: bool = True) -> str:
    """An identifier the platform compares with its own (``task_id``, ``page_id``, ...): it is echoed exactly, so it must survive cleaning."""
    if value in (None, "") and not required:
        return ""
    text = clean(value, limit)
    if not text or text != value:
        raise _bad(f"{name} must be a plain text of 1 to {limit} characters.", field=name)
    return text


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _not_json(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _decimal(value: Any, field_name: str) -> Decimal:
    """A money amount written as a number or a decimal string. A bool, NaN, infinity or a negative number is not an amount."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _bad(f"{field_name} must be a number.", field=field_name)
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation as error:
        raise _bad(f"{field_name} must be a number.", field=field_name) from error
    if not amount.is_finite() or amount < 0 or amount > Decimal("1e9"):
        raise _bad(f"{field_name} must be a non-negative number.", field=field_name)
    return amount


# ---------------------------------------------------------------------------------- the structure
def _slots(book_spec: dict[str, Any]) -> tuple[Slot, ...]:
    order = book_spec.get("page_order")
    if order is None:
        order = book_spec.get("page_roles")  # the other spelling in the owner's guides
    if not isinstance(order, list) or not order:
        raise _bad("book_spec.page_order must list at least one page.", field="book_spec.page_order")
    if len(order) > MAX_PAGES:
        raise _bad(f"book_spec.page_order lists more than {MAX_PAGES} pages.", field="book_spec.page_order")
    slots: list[Slot] = []
    for number, item in enumerate(order, start=1):
        if isinstance(item, str):  # a bare role: the page ids are then the agent's to name
            page_id, role, flag = f"page_{number:03d}", _ident(item, 64, "book_spec.page_roles"), None
        elif isinstance(item, dict):
            page_id, role, flag = (
                _ident(item.get("page_id"), 128, "book_spec.page_order.page_id"),
                _ident(item.get("page_role"), 64, "book_spec.page_order.page_role"),
                item.get("requires_image"),
            )
        else:
            page_id = role = ""
            flag = None
        if not page_id or not role:
            raise _bad(
                "Every page in book_spec.page_order needs a page_id and a page_role.",
                field="book_spec.page_order",
                index=number - 1,
            )
        slots.append(
            Slot(page_id, role, flag if isinstance(flag, bool) else True)
        )  # a page is drawn unless the task says it needs no image
    if len({s.page_id for s in slots}) != len(slots):
        raise _bad("book_spec.page_order contains duplicate page_id values.", field="book_spec.page_order")
    count = _whole(book_spec.get("required_page_count"))
    if count is not None and count != len(slots):
        raise _bad(
            "book_spec.required_page_count does not match the pages listed.",
            field="book_spec.required_page_count",
            listed=len(slots),
            stated=count,
        )
    return tuple(slots)


def _characters(raw: list[Any]) -> tuple[Character, ...]:
    if not raw or len(raw) > MAX_CHARACTERS:
        raise _bad(f"characters must list between 1 and {MAX_CHARACTERS} characters.", field="characters")
    people: list[Character] = []
    for number, item in enumerate(raw, start=1):
        if not isinstance(item, dict) or not clean(item.get("name"), 80):
            raise _bad("Every character needs a name.", field="characters", index=number - 1)
        anchors = item.get("identity_anchors")
        age = _whole(item.get("age"))
        people.append(
            Character(
                character_id=_ident(item.get("character_id"), 128, "characters.character_id", required=False)
                or f"char_{number:03d}",
                name=clean(item["name"], 80),
                kind=clean(item.get("type"), 32) or "person",
                age=age if age is not None and 0 <= age <= 130 else None,
                interests=_texts(item.get("interests"), 80, 8),
                anchors={clean(k, 40): clean(v, 120) for k, v in list(anchors.items())[:12]}
                if isinstance(anchors, dict)
                else {},
                reference_asset_ids=_ids(item.get("reference_asset_ids"), 128, 8),
                required_attributes=_texts(item.get("required_identity_attributes"), 40, 12),
            )
        )
    if len({p.character_id for p in people}) != len(people):
        raise _bad("characters contains duplicate character_id values.", field="characters")
    return tuple(people)


def parse_task(raw: bytes) -> Task:
    """The task in ``raw`` (the body of ``POST /v1/solve``), or the typed failure that tells the platform why it is not one."""
    try:
        data = json.loads(raw, parse_constant=_not_json)
    except (ValueError, RecursionError) as error:
        raise _bad("The task is not valid JSON.") from error
    if not isinstance(data, dict):
        raise _bad("The task must be a JSON object.")
    version = data.get("protocol_version")
    if not isinstance(version, str):
        raise _bad("protocol_version is required (a string).", field="protocol_version")
    if version != config.PROTOCOL_VERSION:
        raise AgentFailure(
            Code.UNSUPPORTED_SCHEMA,
            "Unsupported protocol_version.",
            received=version,
            supported=[config.PROTOCOL_VERSION],
        )
    spec = data.get("book_spec")
    if (
        isinstance(spec, dict)
        and "schema_version" in spec
        and spec["schema_version"] not in config.SUPPORTED_BOOK_SCHEMAS
    ):
        raise AgentFailure(
            Code.UNSUPPORTED_SCHEMA,
            "Unsupported book_spec.schema_version.",
            received=spec["schema_version"],
            supported=list(config.SUPPORTED_BOOK_SCHEMAS),
        )
    required: dict[str, type] = {
        "task_id": str,
        "challenge_id": str,
        "book_spec": dict,
        "characters": list,
        "generation_policy": dict,
    }
    missing = [name for name in required if name not in data]
    if missing:
        raise _bad("Required fields are missing.", missing=missing)
    wrong = [name for name, kind in required.items() if not isinstance(data[name], kind)]
    if wrong:
        raise _bad("Fields have the wrong type.", wrong_type=wrong)
    if data["challenge_id"] != config.CHALLENGE_ID:
        raise _bad("Unsupported challenge_id.", field="challenge_id", supported=[config.CHALLENGE_ID])
    task_id = _ident(data["task_id"], 128, "task_id")

    policy = data["generation_policy"]
    if "max_generation_cost_usd" not in policy:
        raise _bad(
            "generation_policy.max_generation_cost_usd is required.", field="generation_policy.max_generation_cost_usd"
        )
    budget = _decimal(policy["max_generation_cost_usd"], "generation_policy.max_generation_cost_usd")
    deadline = policy.get("deadline_seconds", 900)
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not 0 < deadline < 86400:
        raise _bad(
            "generation_policy.deadline_seconds must be a positive number of seconds.",
            field="generation_policy.deadline_seconds",
        )
    cycles = _whole(policy.get("max_repair_cycles", 2))
    if cycles is None or cycles < 0:
        raise _bad(
            "generation_policy.max_repair_cycles must be a whole number, 0 or more.",
            field="generation_policy.max_repair_cycles",
        )

    profile = spec.get("render_profile") if isinstance(spec.get("render_profile"), dict) else {}
    min_px = _whole(profile.get("min_px"))
    max_bytes = _whole(profile.get("max_bytes"))
    mimes = _texts(profile.get("allowed_mime_types"), 40, 8) or config.DEFAULT_IMAGE_MIME_TYPES
    story = data.get("story_requirements") if isinstance(data.get("story_requirements"), dict) else {}

    return Task(
        protocol_version=version,
        task_id=task_id,
        round_id=_ident(data.get("round_id"), 128, "round_id", required=False),
        challenge_id=data["challenge_id"],
        problem_id=_ident(data.get("problem_id"), 128, "problem_id", required=False) or task_id,
        slots=_slots(spec),
        characters=_characters(data["characters"]),
        language=clean(spec.get("language"), 16) or "en",
        regional_variant=clean(spec.get("regional_variant"), 40),
        age_band=clean(spec.get("age_band"), 40),
        theme=clean(spec.get("theme"), 120),
        subject=clean(spec.get("subject"), 200),
        central_message=clean(spec.get("central_message"), 300),
        style_id=clean(spec.get("style_id"), 64) or "WATERCOLOR",
        premise=clean(story.get("premise"), 2000),
        setting=clean(story.get("setting"), 300),
        required_events=_texts(story.get("required_events"), 300, 20),
        prohibited_content=_texts(story.get("prohibited_content"), 80, 40),
        ending_requirements=_texts(story.get("ending_requirements"), 300, 10),
        min_px=min_px if min_px and min_px > 0 else config.DEFAULT_MIN_PX,
        max_image_bytes=min(
            max_bytes if max_bytes and max_bytes > 0 else config.DEFAULT_MAX_IMAGE_BYTES, config.HARD_MAX_IMAGE_BYTES
        ),
        mime_types=tuple(mimes),
        budget_usd=budget,
        deadline_seconds=float(deadline),
        repair_cycles=min(cycles, config.MAX_REPAIR_CYCLES),
        allowed_models=_texts(policy.get("allowed_model_ids"), 200, 200),
    )
