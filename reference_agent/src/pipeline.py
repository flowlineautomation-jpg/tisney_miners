"""The book: references, one plan, one picture per page, one upload per picture, one manifest.

Cheapest first. Reference photos (if the task has any) are read once and turned into words; the whole story is planned and checked with ONE
text call before any picture is paid for; the pictures are drawn, checked and repaired by :mod:`src.paint`; only then is the book assembled.
Failures are typed (``src.errors``): a page that could not be made good is ``4020``, a reference file that could not be had is ``1040``,
the money or the time running out is ``3010`` / ``3020``, and nothing is ever returned as a placeholder book. A task whose budget could not
pay for any book is ``3010`` before the first call.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from src import bible, config, craft, images, references, story
from src.context import Context, Drawn
from src.errors import AgentFailure, Code
from src.gateway import UnusableAnswer
from src.logs import log, secrets_in
from src.paint import Painter

__all__ = ["Context", "Drawn", "canonical_json", "make_story", "solve"]


def canonical_json(value: Any) -> str:
    """The serialization the submission digest is computed over."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ------------------------------------------------------------------------------------- the story
def _editor(ctx: Context, plan: dict[str, Any], attempt: int) -> list[str]:
    """The editor's advice on a plan that has passed every check the code can make: the story is read as a child would meet it (a story
    that stops before its problem is solved is an incomplete one). ``[]`` when it is complete, and also when there is no editor
    to be had (no room in the budget, an answer nobody can read, a call that failed): an editor never fails the book."""
    assert ctx.planner is not None
    claim = ctx.planner.try_claim(("text",), "story check")
    if claim is None:
        return []
    try:
        answer = ctx.gateway.chat(
            ctx.text_model,
            story.check_messages(ctx.task, plan),
            max_tokens=config.STORY_CHECK_MAX_TOKENS,
            what="story check",
            temperature=0.0,
            repair=attempt - 1,
        )
        complete, missing = story.parse_check(answer.text())
    except (UnusableAnswer, ValueError) as error:
        log("story.check_unusable", level="warning", attempt=attempt, error=type(error).__name__)
        return []
    except AgentFailure as failure:
        log("story.check_failed", level="warning", attempt=attempt, code=int(failure.code))
        return []
    finally:
        claim.release()
    if complete:
        log("story.complete", attempt=attempt)
        return []
    log("story.incomplete", attempt=attempt, missing=missing)
    return [f"the story is not finished on the story pages: {missing or 'it has no ending that solves the problem'}"]


def make_story(ctx: Context) -> dict[str, Any]:
    """The checked plan. What the code can settle is settled first (:func:`story.repair_plan`: the people named in the covers' scenes), so that a
    model that ignores it cannot cost the book. Then a plan with a *problem* is asked for again with the problems listed; one with only *advice*
    is asked for once more while repairs remain, and is used as it is after that (a good story with a small flaw beats no book).

    A plan that passes every check of the code is read once by an editor (:func:`_editor`) while a repair is left: a story that is not
    finished on its story pages is *advice* too, with what it lacks said in words, because a book whose story stops short fails."""
    task = ctx.task
    attempts = 1 + task.repair_cycles
    problems: list[str] = []
    tokens = story.plan_tokens(len(task.slots))
    usable: dict[str, Any] | None = None  # the last plan that had no problem, only advice
    for attempt in range(1, attempts + 1):
        advice: list[str] = []
        try:
            answer = ctx.gateway.chat(
                ctx.text_model,
                story.plan_messages(task, problems or None, ctx.photo_looks),
                max_tokens=tokens,
                what="story planning",
                repair=attempt - 1,
            )
            try:
                plan = story.parse_plan(answer.text())
            except ValueError:
                if answer.finish_reason() == "length":
                    tokens = min(config.PLAN_TOKENS_CAP, int(tokens * 1.6))
                    raise ValueError("the reply was cut off before the JSON was complete: be more concise") from None
                raise
            plan, repaired = story.repair_plan(plan, task)
            if repaired:
                log("story.repaired", attempt=attempt, pages=repaired[:6])
            problems = story.plan_problems(plan, task)
            if not problems:
                advice = story.plan_advice(plan, task)
                if (
                    not advice and attempt < attempts
                ):  # the last plan is used as it is: a verdict then could change nothing
                    advice = _editor(ctx, plan, attempt)
        except (UnusableAnswer, ValueError) as error:
            plan, problems = {}, [f"the reply was unusable: {error}"]
        if not problems:
            if not advice:
                return plan
            usable, problems = plan, advice
            log("story.advice", attempt=attempt, count=len(advice))
            continue
        log("story.problems", level="warning", attempt=attempt, count=len(problems))
    if usable is not None:
        return usable
    raise AgentFailure(
        Code.QUALITY_REPAIR_EXHAUSTED,
        f"Could not produce a valid story plan after {attempts} attempts.",
        attempts=attempts,
        problems=problems[:5],
    )


# ----------------------------------------------------------------------------------------- the book
def _present(ctx: Context, scene: str, role: str) -> list[str]:
    """The characters a page shows: all of them on the cover, none on the back cover, and on a story page those its scene names."""
    everyone = [c.character_id for c in ctx.task.characters]
    if role == "back_cover":
        return []
    if role == "cover":
        return everyone
    named = [
        c.character_id
        for c in ctx.task.characters
        if re.search(rf"(?<!\w){re.escape(c.name)}(?!\w)", scene, re.IGNORECASE)
    ]
    return named or everyone


def assemble(
    ctx: Context, plan: dict[str, Any], drawn: dict[str, Drawn], started: str, report: dict[str, Any] | None = None
) -> dict[str, Any]:
    task = ctx.task
    written = {p["page_id"]: p for p in plan["pages"]}
    pages: list[dict[str, Any]] = []
    for number, slot in enumerate(task.slots, start=1):
        text = written[slot.page_id]
        page: dict[str, Any] = {
            "page_id": slot.page_id,
            "page_role": slot.page_role,
            "page_number": number,
            "text_blocks": [{"block_id": f"{slot.page_id}_t1", "text": text["text"].strip()}],
            "image_assets": [],
            "scene_description": text["scene"].strip(),
            "character_ids": _present(ctx, text["scene"], slot.page_role),
            "asset_hashes": [],
        }
        picture = drawn.get(slot.page_id)
        if picture is not None:
            page["image_assets"] = [
                {
                    "asset_id": picture.asset_id,
                    "role": "illustration",
                    "mime_type": picture.mime,
                    "width": picture.width,
                    "height": picture.height,
                    "sha256": picture.sha256,
                    "storage_ref": picture.storage_ref,
                    "task_id": task.task_id,
                    "page_id": slot.page_id,
                }
            ]
            page["asset_hashes"] = [picture.sha256]
        pages.append(page)
    names = " and ".join(c.name for c in task.characters)
    book = {
        "title": plan["title"].strip() or f"{names}'s {task.subject or 'story'}",
        "language": task.language,
        "age_band": task.age_band,
        "theme": task.theme,
        "subject": task.subject,
        "style_id": task.style_id,
        "book_schema_version": "1.0",
        "required_page_count": len(pages),
        "pages": pages,
    }
    assert ctx.bible is not None
    spent = ctx.limits.spent
    profile = craft.writing_profile(task.age_band)
    return {
        "protocol_version": task.protocol_version,
        "round_id": task.round_id,
        "challenge_id": task.challenge_id,
        "task_id": task.task_id,
        "problem_id": task.problem_id,
        "status": "ok",
        "submission_digest": "sha256:" + hashlib.sha256(canonical_json(book).encode("utf-8")).hexdigest(),
        "book": book,
        "character_bible": ctx.bible.manifest_characters(),
        "story_outline": {
            **story.outline_of(plan, task),
            "style_bible": ctx.bible.manifest_style(),
            "supporting_characters": dict(ctx.bible.supporting),
            "writing": {"words_per_story_page": [profile.low, profile.high], "language": task.language},
        },
        "revision_manifest": {"changed_pages": [], "preserved_pages": []},
        # Diagnostic only: the platform's own ledger is the only authoritative cost.
        "execution_summary": {
            "started_at": started,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "agent_version": config.AGENT_VERSION,
            "reported_cost_usd": None if spent is None else float(spent),
            "gateway_calls": ctx.limits.calls,
            "models": {"text": ctx.text_model, "vision": ctx.vision_model, "image": ctx.image_model},
            "reference_photos": ctx.photo_reports,
            "quality": report or {},
        },
    }


def solve(ctx: Context, *, now: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """References, plan, draw, deliver, assemble. Raises :class:`AgentFailure` (typed) for anything that stops the book."""
    started = (now or (lambda: datetime.now(timezone.utc)))().isoformat()
    ctx.limits.before_call("the start of the task")
    ctx.limits.require_book_budget()
    assert ctx.planner is not None
    if any(c.reference_asset_ids for c in ctx.task.characters):
        found = references.study(ctx.task, ctx.store, ctx.gateway, ctx.planner, ctx.vision_model)
        ctx.photo_looks, ctx.photo_reports = found.looks, found.photos
    plan = make_story(ctx)
    ctx.bible = bible.build(ctx.task, ctx.photo_looks, plan)
    scenes = {p["page_id"]: p["scene"] for p in plan["pages"]}
    ids = images.asset_ids(ctx.task.task_id, [s.page_id for s in ctx.task.slots if s.requires_image])
    painter = Painter(ctx, scenes, ids)
    drawn = painter.run()
    submission = assemble(ctx, plan, drawn, started, painter.report())
    leaked = secrets_in(json.dumps(submission, ensure_ascii=False))
    if leaked:  # cannot happen unless a model was shown a token: fail closed rather than return one
        raise AgentFailure(
            Code.INTERNAL_AGENT_ERROR,
            "The book would have contained a credential; it was not returned.",
            count=len(leaked),
        )
    _save(ctx, submission)
    return submission


def _save(ctx: Context, submission: dict[str, Any]) -> None:
    images.write_local(
        ctx.output_dir / "submission.json", json.dumps(submission, ensure_ascii=False, indent=1).encode("utf-8")
    )
