"""The two bibles: who the characters are and how the book is painted, merged from the task, the reference photos and the planner."""

from __future__ import annotations

from typing import Any

from src import bible

from tests.reference_agent.helpers import task_of
from tools.virtual_platform import plan_for


def test_the_task_wins_then_the_photo_then_the_planner() -> None:
    task = task_of()  # Lisa: hair "curly red", clothing "green dress"
    photo = {"hair": "straight black", "eyes": "brown", "clothing": "a blue coat"}
    plan: dict[str, Any] = {
        "character_bible": [
            {"character_id": "char_001", "anchors": {"hair": "blond", "eyes": "green", "signature_item": "red boots"}}
        ]
    }

    lisa = bible.build(task, {"char_001": photo}, plan).figures[0]

    assert lisa.anchors == {
        "hair": "curly red",
        "clothing": "green dress",
        "eyes": "brown",
        "signature_item": "red boots",
    }
    assert lisa.sources == {
        "hair": "task",
        "clothing": "task",
        "eyes": "reference_photo",
        "signature_item": "story_plan",
    }


def test_an_attribute_has_one_name_however_it_is_spelled() -> None:
    assert [
        bible.key_of(k) for k in ("Hair Colour", "hair_color", " HAIRSTYLE ", "Outfit", "skin", "Eye-Color", "x y")
    ] == [
        "hair",
        "hair",
        "hair",
        "clothing",
        "skin_tone",
        "eyes",
        "x_y",
    ]


def test_an_attribute_written_two_ways_is_one_attribute() -> None:
    merged = bible.anchors_of({"Hair": "red", "hair_color": "brown", "outfit": "a hat"})

    assert merged == {"hair": "red", "clothing": "a hat"}


def test_a_look_that_says_nothing_is_not_a_look() -> None:
    found = bible.anchors_of(
        {"hair": "n/a", "skin_tone": "None", "eyes": "not visible", "clothing": "unknown", "build": "slight", "x": ""}
    )

    assert found == {"build": "slight"}


def test_looks_are_cut_and_bounded_and_not_trusted_to_be_text() -> None:
    found = bible.anchors_of({f"k{n}": "v" * 500 for n in range(100)} | {"num": 5, "lst": ["a"], "nested": {"a": "b"}})

    assert len(found) <= bible.MAX_ANCHORS * 2 and all(len(v) <= 140 for v in found.values()) and "num" not in found
    assert bible.anchors_of("not a dict") == {} and bible.anchors_of(None) == {}


def test_a_biography_is_not_a_list_of_attributes() -> None:
    plan = {
        "character_bible": [
            {
                "character_id": "char_001",
                "contextual": ["Lisa is a curious and brave seven-year-old girl", "pose", "mood"],
            }
        ]
    }

    lisa = bible.build(task_of(), {}, plan).figures[0]

    assert lisa.contextual == ("pose", "mood")
    assert (
        bible.build(
            task_of(),
            {},
            {"character_bible": [{"character_id": "char_001", "contextual": ["a long sentence about her day"]}]},
        )
        .figures[0]
        .contextual
        == bible.CONTEXTUAL
    )


def test_a_planner_that_leaves_out_a_character_changes_nothing_for_that_character() -> None:
    task = task_of()

    figures = bible.build(
        task, {}, {"character_bible": [{"character_id": "char_002", "anchors": {"eyes": "blue"}}]}
    ).figures

    assert (
        figures[0].anchors == {"hair": "curly red", "clothing": "green dress"} and figures[1].anchors["eyes"] == "blue"
    )


def test_a_planner_that_sends_rubbish_gives_the_bible_the_tasks_own_looks() -> None:
    for plan in (
        None,
        {},
        {"character_bible": "x"},
        {"character_bible": [1, None, {"character_id": 5}]},
        {"style_bible": []},
    ):
        figures = bible.build(task_of(), {}, plan).figures  # type: ignore[arg-type]

        assert figures[0].anchors == {"hair": "curly red", "clothing": "green dress"}


def test_the_style_bible_is_the_planners_palette_or_the_default_and_always_names_the_medium_and_the_framing() -> None:
    task = task_of()
    plan = plan_for({"characters": [], "pages": [{"page_id": "p", "page_role": "story"}], "subject": "s"})

    own = bible.build(task, {}, plan)
    default = bible.build(task, {}, {"style_bible": {"palette": ["red"]}})  # fewer than three colours: not a palette

    assert own.palette == ("warm ochre", "sage green", "dusty blue", "soft coral") and own.light and own.mood
    assert default.palette == bible.DEFAULT_PALETTE
    for style in (own.style_text(), default.style_text()):
        assert "watercolor" in style and "full-bleed" in style and "Palette (the same on every page)" in style


def test_recurring_characters_the_planner_adds_look_the_same_on_every_page() -> None:
    task = task_of()
    plan = {
        "supporting_characters": [
            {"name": "Mr Mateo", "looks": {"hair": "white beard", "clothing": "blue cap"}},
            {"name": "Lisa", "looks": {"hair": "x"}},  # a task character is not a supporting one
            {"name": "", "looks": {"hair": "x"}},
            {"name": "Ghost", "looks": {}},
            "not a dict",
        ]
    }

    book = bible.build(task, {}, plan)

    assert list(book.supporting) == ["Mr Mateo"]
    assert "Mr Mateo (a recurring character): hair: white beard; clothing: blue cap" in book.characters_text()


def test_the_manifest_form_names_its_sources_and_keeps_the_invariant_looks_apart_from_the_contextual() -> None:
    task = task_of()
    entry = bible.build(task, {"char_001": {"eyes": "brown"}}, None).manifest_characters()[0]

    assert entry["character_id"] == "char_001" and entry["name"] == "Lisa" and entry["character_type"] == "person"
    assert entry["invariant_attributes"] == ["clothing", "eyes", "hair"] and "pose" in entry["contextual_attributes"]
    assert entry["identity_anchors"]["eyes"] == "brown" and entry["anchor_sources"]["eyes"] == "reference_photo"
    assert set(entry["invariant_attributes"]).isdisjoint(entry["contextual_attributes"])
