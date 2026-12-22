"""Small builders shared by the reference agent's tests."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from src.main import Agent

from tools.virtual_platform import VirtualPlatform, brief_of, is_story_check, make_png, sample_task


class Rig:
    """An agent in front of a virtual platform; ``sleeps`` records the waits it would have made (so that no test really waits)."""

    def __init__(self, platform: VirtualPlatform, output: Path) -> None:
        self.platform = platform
        self.output = output
        self.sleeps: list[float] = []
        self.agent = Agent(platform.env, output_dir=output, sleep=self.sleeps.append)

    def solve(self, task: dict[str, Any] | bytes | None = None) -> tuple[int, dict[str, Any]]:
        body = task if isinstance(task, bytes) else json.dumps(task if task is not None else sample_task()).encode()
        return self.agent.solve(body)


def plan_calls(platform: VirtualPlatform) -> list[Any]:
    """The calls that ask for a plan: a text call that carries the book's brief. (The editor's read of a finished story is a text call too.)"""
    return [c for c in platform.calls("TEXT_GENERATION") if brief_of(c.body["messages"]) is not None]


def asks_for_a_plan(call: Any) -> bool:
    """For a ``gateway_rules`` rule that scripts the planner: only the call that asks for a plan, not the editor's read of the story."""
    return call.operation == "TEXT_GENERATION" and brief_of(call.body["messages"]) is not None


def check_calls(platform: VirtualPlatform) -> list[Any]:
    """The calls in which the editor reads a finished story."""
    return [c for c in platform.calls("TEXT_GENERATION") if is_story_check(c.body["messages"])]


def provider_text(text: str) -> dict[str, Any]:
    return {"id": "gen-x", "choices": [{"index": 0, "message": {"role": "assistant", "content": text}}], "usage": {}}


def provider_image(data: bytes, mime: str = "image/png") -> dict[str, Any]:
    url = f"data:{mime};base64," + base64.b64encode(data).decode()
    message = {"role": "assistant", "content": "ok", "images": [{"type": "image_url", "image_url": {"url": url}}]}
    return {"id": "gen-x", "choices": [{"index": 0, "message": message}]}


def png(size: int = 64, seed: str = "s") -> bytes:
    return make_png(size, seed)


def task_of(*, pages: int = 4, **spec: Any) -> Any:
    """A parsed ``Task`` from ``sample_task`` (keyword arguments as for it): for tests of the parts that take a task and no platform."""
    from src.task import parse_task

    return parse_task(json.dumps(sample_task(pages, **spec)).encode())


def critic_json(**changes: Any) -> str:
    """A page critic's reply: every check passes unless a keyword says otherwise (``characters="fail"``, ``score=3``, ``problems=[...]``)."""
    verdict: dict[str, Any] = {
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
    verdict.update(changes)
    return json.dumps(verdict)


def review_json(**changes: Any) -> str:
    """The book review's reply: consistent unless a keyword says otherwise (``characters="fail"``, ``worst=3``)."""
    verdict: dict[str, Any] = {
        "characters": "pass",
        "style": "pass",
        "score": 9,
        "worst": None,
        "problem": "",
        "fix": "",
    }
    verdict.update(changes)
    return json.dumps(verdict)
