"""Which models a book uses: the defaults, the approved list of the round, the image's own settings, and the vision model that must see."""

from __future__ import annotations

import pytest
from src import config
from src.errors import AgentFailure, Code
from src.main import choose_models

from tests.reference_agent.helpers import task_of


def task_allowing(*models: str):  # type: ignore[no-untyped-def]
    import json

    from src.task import parse_task

    from tools.virtual_platform import sample_task

    raw = sample_task()
    raw["generation_policy"]["allowed_model_ids"] = list(models)
    return parse_task(json.dumps(raw).encode())


def test_the_defaults_are_a_cheap_model_that_reads_and_looks_and_a_picture_model() -> None:
    models = choose_models(task_of(), {})

    assert (models.text, models.vision, models.image) == (
        "google/gemini-2.5-flash-lite",
        "google/gemini-2.5-flash-lite",
        "google/gemini-2.5-flash-image",
    )
    assert models.text == config.DEFAULT_TEXT_MODEL and models.image == config.DEFAULT_IMAGE_MODEL


def test_the_defaults_are_used_when_the_round_approves_them() -> None:
    task = task_allowing("x/other", config.DEFAULT_TEXT_MODEL, config.DEFAULT_IMAGE_MODEL)

    assert (
        choose_models(task, {}).text == config.DEFAULT_TEXT_MODEL
        and choose_models(task, {}).vision == config.DEFAULT_VISION_MODEL
    )


def test_when_the_defaults_are_not_approved_a_model_is_picked_from_the_list_that_fits_each_job() -> None:
    task = task_allowing("acme/flux-painter", "acme/storyteller", "acme/gpt-4o-mini")

    models = choose_models(task, {})

    assert models.text == "acme/storyteller" and models.image == "acme/flux-painter"
    assert models.vision == "acme/gpt-4o-mini"  # the first approved model whose name says it sees


def test_a_text_model_that_sees_is_its_own_eyes() -> None:
    task = task_allowing("acme/painter-image", "acme/claude-small")

    models = choose_models(task, {})

    assert models.text == "acme/claude-small" and models.vision == "acme/claude-small"


def test_when_no_approved_model_can_be_told_to_see_the_text_model_looks_and_it_is_said(
    capsys: pytest.CaptureFixture[str],
) -> None:
    task = task_allowing("acme/storyteller", "acme/flux-painter")

    models = choose_models(task, {})

    assert models.vision == "acme/storyteller" and "models.vision_assumed" in capsys.readouterr().err


def test_a_picture_model_is_never_chosen_to_look() -> None:
    task = task_allowing("acme/gemini-image", "acme/writer")

    assert choose_models(task, {}).vision == "acme/writer"


def test_no_approved_model_that_can_draw_or_write_is_a_typed_refusal_before_anything_is_spent() -> None:
    with pytest.raises(AgentFailure) as only_text:
        choose_models(task_allowing("acme/storyteller"), {})
    with pytest.raises(AgentFailure) as only_images:
        choose_models(task_allowing("acme/flux-painter"), {})

    assert only_text.value.code == only_images.value.code == Code.GENERATION_FAILED
    assert "draw" in only_text.value.message and "write" in only_images.value.message


def test_a_model_set_in_the_image_wins_when_it_is_approved_and_is_refused_when_it_is_not() -> None:
    env = {"TISNEY_TEXT_MODEL": "me/writer", "TISNEY_VISION_MODEL": "me/eyes", "TISNEY_IMAGE_MODEL": "me/painter"}

    models = choose_models(task_of(), env)
    assert (models.text, models.vision, models.image) == ("me/writer", "me/eyes", "me/painter")
    for setting in env:
        with pytest.raises(AgentFailure) as raised:
            choose_models(task_allowing("acme/storyteller", "acme/flux-painter"), {setting: "me/anything"})
        assert raised.value.code == Code.GENERATION_FAILED and setting in raised.value.message


def test_a_blank_setting_is_no_setting() -> None:
    assert (
        choose_models(task_of(), {"TISNEY_TEXT_MODEL": "   ", "TISNEY_VISION_MODEL": ""}).text
        == config.DEFAULT_TEXT_MODEL
    )
