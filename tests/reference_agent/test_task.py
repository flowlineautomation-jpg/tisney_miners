"""Reading a task: strict about what the book needs, tolerant of everything else (what screening probes first)."""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from typing import Any

import pytest
from src.errors import AgentFailure, Code
from src.task import parse_task

from tools.virtual_platform import sample_task


def parse(task: Any) -> Any:
    return parse_task(task if isinstance(task, bytes) else json.dumps(task).encode())


def failure_of(task: Any) -> AgentFailure:
    with pytest.raises(AgentFailure) as raised:
        parse(task)
    return raised.value


def mutated(mutate: Any) -> dict[str, Any]:
    task = copy.deepcopy(sample_task())
    mutate(task)
    return task


def test_a_good_task_is_read_completely() -> None:
    task = parse(sample_task(5, budget="1.250000"))

    assert [(s.page_id, s.page_role, s.requires_image) for s in task.slots][:2] == [
        ("page_001", "cover", True),
        ("page_002", "story", True),
    ]
    assert len(task.slots) == 5 and task.slots[-1].page_role == "back_cover"
    assert [c.name for c in task.characters] == ["Lisa", "Max"] and task.characters[0].anchors["hair"] == "curly red"
    assert task.budget_usd == Decimal("1.250000") and task.deadline_seconds == 900 and task.repair_cycles == 2
    assert task.min_px == 64 and task.max_image_bytes == 5_000_000 and task.mime_types == ("image/png", "image/jpeg")
    assert (task.task_id, task.problem_id, task.round_id) == ("WC-01", "WC-01", "2D_WATERCOLOR_2026-12-16")


@pytest.mark.parametrize("budget", [1.2, 1, "1.20", "1.200000"])
def test_a_budget_may_be_a_number_or_a_decimal_string(budget: Any) -> None:
    assert parse(sample_task(budget=budget)).budget_usd == Decimal(str(budget))


def test_unknown_fields_are_ignored_everywhere() -> None:
    task = mutated(
        lambda t: (
            t.update(surprise=1),
            t["book_spec"].update(extra=[1]),
            t["characters"][0].update(shoe_size=9),
            t["generation_policy"].update(x=None),
        )
    )

    assert parse(task).task_id == "WC-01"


def test_page_roles_is_accepted_for_the_page_list() -> None:
    def spelling(task: dict[str, Any]) -> None:
        spec = task["book_spec"]
        spec["page_roles"] = [p["page_role"] for p in spec.pop("page_order")]
        del spec["required_page_count"]

    task = parse(mutated(spelling))

    assert [s.page_id for s in task.slots] == ["page_001", "page_002", "page_003", "page_004"]


def test_a_page_is_drawn_unless_the_task_says_it_needs_no_image() -> None:
    def no_image(task: dict[str, Any]) -> None:
        task["book_spec"]["page_order"][-1]["requires_image"] = False

    assert [s.requires_image for s in parse(mutated(no_image)).slots] == [True, True, True, False]


def test_a_task_that_is_not_an_object_is_invalid() -> None:
    assert failure_of(b"[1, 2]").code == Code.INVALID_TASK
    assert "must be a JSON object" in failure_of(b'"x"').message


@pytest.mark.parametrize(
    "raw", [b"", b"{", b"not json", b'{"a": NaN}', b'{"a": Infinity}', b"\xff\xfe", b"[" * 100_000]
)
def test_a_body_that_is_not_json_is_invalid(raw: bytes) -> None:
    assert failure_of(raw).code == Code.INVALID_TASK


@pytest.mark.parametrize(
    ("mutate", "field"),
    [
        (lambda t: t.pop("protocol_version"), "protocol_version"),
        (lambda t: t.update(protocol_version=1), "protocol_version"),
        (lambda t: t.pop("task_id"), "task_id"),
        (lambda t: t.update(task_id=""), "task_id"),
        (lambda t: t.update(task_id=7), "task_id"),
        (lambda t: t.pop("challenge_id"), "challenge_id"),
        (lambda t: t.update(challenge_id="3D_CLAY"), "challenge_id"),
        (lambda t: t.pop("book_spec"), "book_spec"),
        (lambda t: t.update(book_spec=[]), "book_spec"),
        (lambda t: t.pop("characters"), "characters"),
        (lambda t: t.update(characters={}), "characters"),
        (lambda t: t.update(characters=[]), "characters"),
        (lambda t: t["characters"].append("Bob"), "characters"),
        (lambda t: t["characters"][0].pop("name"), "characters"),
        (lambda t: t["characters"][1].update(character_id=t["characters"][0]["character_id"]), "characters"),
        (lambda t: t.pop("generation_policy"), "generation_policy"),
        (lambda t: t["generation_policy"].pop("max_generation_cost_usd"), "generation_policy.max_generation_cost_usd"),
        (
            lambda t: t["generation_policy"].update(max_generation_cost_usd=True),
            "generation_policy.max_generation_cost_usd",
        ),
        (
            lambda t: t["generation_policy"].update(max_generation_cost_usd="a lot"),
            "generation_policy.max_generation_cost_usd",
        ),
        (
            lambda t: t["generation_policy"].update(max_generation_cost_usd="-1"),
            "generation_policy.max_generation_cost_usd",
        ),
        (
            lambda t: t["generation_policy"].update(max_generation_cost_usd="NaN"),
            "generation_policy.max_generation_cost_usd",
        ),
        (lambda t: t["generation_policy"].update(deadline_seconds=0), "generation_policy.deadline_seconds"),
        (lambda t: t["generation_policy"].update(deadline_seconds="900"), "generation_policy.deadline_seconds"),
        (lambda t: t["generation_policy"].update(max_repair_cycles=-1), "generation_policy.max_repair_cycles"),
        (lambda t: t["book_spec"].pop("page_order"), "book_spec.page_order"),
        (lambda t: t["book_spec"].update(page_order=[]), "book_spec.page_order"),
        (lambda t: t["book_spec"].update(page_order=[{"page_id": "a"}]), "book_spec.page_order"),
        (
            lambda t: t["book_spec"].update(
                page_order=[{"page_id": "a", "page_role": "cover"}, {"page_id": "a", "page_role": "story"}],
                required_page_count=2,
            ),
            "book_spec.page_order",
        ),
        (
            lambda t: t["book_spec"].update(
                page_order=[{"page_id": f"p{n}", "page_role": "story"} for n in range(65)], required_page_count=65
            ),
            "book_spec.page_order",
        ),
        (lambda t: t["book_spec"].update(required_page_count=9), "book_spec.required_page_count"),
    ],
)
def test_a_malformed_task_is_1010(mutate: Any, field: str) -> None:
    failure = failure_of(mutated(mutate))

    assert failure.code == Code.INVALID_TASK
    assert field in json.dumps(failure.detail) + failure.message


def test_a_protocol_this_agent_does_not_speak_is_1020() -> None:
    failure = failure_of(mutated(lambda t: t.update(protocol_version="2.0")))

    assert (
        failure.code == Code.UNSUPPORTED_SCHEMA
        and failure.detail["supported"] == ["1.0"]
        and failure.detail["received"] == "2.0"
    )


def test_a_book_schema_this_agent_does_not_speak_is_1020() -> None:
    assert failure_of(mutated(lambda t: t["book_spec"].update(schema_version="9.9"))).code == Code.UNSUPPORTED_SCHEMA


def test_the_protocol_is_judged_before_the_rest() -> None:
    # screening sends a task that is both wrong in its version and short of fields: the version is what it asks about
    assert failure_of({"protocol_version": "2.0"}).code == Code.UNSUPPORTED_SCHEMA
    assert failure_of({"protocol_version": "1.0"}).code == Code.INVALID_TASK


def test_texts_are_cut_cleaned_and_never_trusted_to_be_small() -> None:
    def long_texts(task: dict[str, Any]) -> None:
        task["story_requirements"]["premise"] = "A" * 10_000
        task["characters"][0]["name"] = "Lisa\x00\x07  the   Brave"
        task["characters"][0]["interests"] = ["x" * 500] * 100

    task = parse(mutated(long_texts))

    assert len(task.premise) == 2000
    assert task.characters[0].name == "Lisa the Brave"
    assert len(task.characters[0].interests) == 8 and len(task.characters[0].interests[0]) == 80


def test_the_repair_allowance_is_capped() -> None:
    assert parse(mutated(lambda t: t["generation_policy"].update(max_repair_cycles=1000))).repair_cycles == 5


def test_a_missing_optional_part_has_a_default() -> None:
    def bare(task: dict[str, Any]) -> None:
        del task["story_requirements"], task["round_id"], task["problem_id"]
        task["book_spec"].pop("render_profile")

    task = parse(mutated(bare))

    assert (task.min_px, task.max_image_bytes, task.problem_id, task.round_id, task.premise) == (
        512,
        10_000_000,
        "WC-01",
        "",
        "",
    )
