"""A book in another language: the planner is told the language, the text is checked to be in it, the scenes stay in English for the painter,
and the manifest says which language the book is in. (Tried live in Spanish with a real model: see the README.)"""

from __future__ import annotations

import json
from typing import Any

from src import story

from tests.reference_agent.helpers import Rig, plan_calls, provider_text
from tools.virtual_platform import Reply, plan_for, sample_task

SPANISH = {
    "cover": "Lisa y Max en el campamento",
    "story": "Lisa y Max fueron al jardín viejo, y allí el guardián les dijo que el día era muy bonito para todos los niños del pueblo.",
    "back_cover": "Fin. Cuidar la naturaleza es cuidar de todos.",
}


def spanish_plan(task: dict[str, Any]) -> dict[str, Any]:
    from src.task import parse_task

    plan = plan_for(story.brief(parse_task(json.dumps(task).encode())))
    roles = {p["page_id"]: p["page_role"] for p in task["book_spec"]["page_order"]}
    for page in plan["pages"]:
        page["text"] = SPANISH[roles[page["page_id"]]]
    plan["title"] = SPANISH["cover"]
    return plan


def test_the_planner_is_told_the_language_and_the_regional_variant_and_the_book_says_which_it_is(rig: Rig) -> None:
    task = sample_task(language="es", regional_variant="es-MX")
    rig.platform.gateway_script.append(Reply(200, provider_text(json.dumps(spanish_plan(task)))))

    status, body = rig.solve(task)

    assert status == 200 and body["book"]["language"] == "es"
    brief = json.loads(
        rig.platform.calls("TEXT_GENERATION")[0]
        .body["messages"][1]["content"]
        .split("\n", 1)[1]
        .rsplit("END BOOK BRIEF", 1)[0]
    )
    assert brief["language"] == "es" and brief["regional_variant"] == "es-MX"
    system = rig.platform.calls("TEXT_GENERATION")[0].body["messages"][0]["content"]
    assert "brief.language" in system and "Scenes and character_bible stay in English" in system
    assert body["book"]["pages"][1]["text_blocks"][0]["text"] == SPANISH["story"]
    assert "Lisa and Max" in body["book"]["pages"][1]["scene_description"]  # the scene is for the painter, in English


def test_an_english_book_for_a_spanish_task_is_asked_for_again_with_the_reason(rig: Rig) -> None:
    task = sample_task(language="es")
    english = plan_for(story.brief(__import__("src.task", fromlist=["x"]).parse_task(json.dumps(task).encode())))
    for page in english["pages"]:
        page["text"] = "Lisa and Max went to the old garden, and the keeper said that they were happy with the day."
    rig.platform.gateway_script.append(Reply(200, provider_text(json.dumps(english))))
    rig.platform.gateway_script.append(Reply(200, provider_text(json.dumps(spanish_plan(task)))))

    status, body = rig.solve(task)

    assert status == 200 and len(plan_calls(rig.platform)) == 2
    assert "the book's language is es" in plan_calls(rig.platform)[1].body["messages"][2]["content"]
    assert body["book"]["pages"][1]["text_blocks"][0]["text"] == SPANISH["story"]


def test_the_painter_is_told_in_english_whatever_the_books_language(rig: Rig) -> None:
    task = sample_task(language="es")
    rig.platform.gateway_script.append(Reply(200, provider_text(json.dumps(spanish_plan(task)))))

    rig.solve(task)

    prompt = rig.platform.calls("IMAGE_GENERATION")[1].body["messages"][0]["content"]
    assert (
        "SCENE: Lisa and Max in a garden" in prompt and "fueron al jardín" not in prompt
    )  # the story text never goes to the painter
    assert "Absolutely no text of any kind" in prompt


def test_a_book_in_a_language_with_another_alphabet_may_respell_the_names(rig: Rig) -> None:
    task = sample_task(language="ru")
    plan = spanish_plan(task)
    for page in plan["pages"]:
        page["text"] = (
            "Лиза и Макс пошли в старый сад, и там сторож сказал им, что день очень красивый для всех детей города."
        )
    plan["title"] = "Лиза и Макс"
    rig.platform.gateway_script.append(Reply(200, provider_text(json.dumps(plan))))

    status, _ = rig.solve(task)

    assert status == 200 and len(plan_calls(rig.platform)) == 1
