"""The book's two bibles: who the characters are (what never changes) and how every page is painted (what never changes either).

A picture model has no memory: each page is a new request, so consistency across pages exists only if every request carries the same
words. The Character Bible is built once, before any picture is paid for, from three sources in a fixed order of trust:

1. the task's own ``identity_anchors`` (the owner's words: never overridden),
2. what a vision model saw in the character's reference photo (``src.references``),
3. what the story planner decided to fill the gaps with (the planner must keep 1 and 2 and add only what is missing).

The Style Bible is the same idea for the paint: a fixed description of the medium (this file) and a palette and light that suit the story
(the planner), repeated word for word on every page.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from src.task import Character, Task, clean

#: how a looks-attribute may be spelled in the task, the photo analysis and the plan: all become the left-hand name
_ALIASES = {
    "hair_color": "hair",
    "hair_colour": "hair",
    "hairstyle": "hair",
    "skin": "skin_tone",
    "skin_color": "skin_tone",
    "skin_colour": "skin_tone",
    "eye_color": "eyes",
    "eye_colour": "eyes",
    "outfit": "clothing",
    "clothes": "clothing",
    "clothing_style": "clothing",
    "age": "age_impression",
    "features": "distinguishing_features",
}
MAX_ANCHORS = 14
CONTEXTUAL = ("pose", "expression", "viewing angle", "lighting")
#: a value that says nothing ("n/a", "none", "not visible") is not a look: planners and vision models write them for what does not apply
_EMPTY = re.compile(
    r"^(?:unknown|n/?a|none|nothing|no|not (?:visible|applicable|clear|shown|seen|sure|specified)|unclear|unsure|unspecified|cannot.*|can't.*)\W*$",
    re.IGNORECASE,
)
MEDIUM = (
    "genuine watercolor on cold-press paper: translucent layered pigment washes, soft wet-on-wet blooms and gradients, a few deliberate "
    "crisp edges, visible granulation and paper grain, soft loose pencil-like linework (never heavy black outlines), white paper left "
    "unpainted for highlights"
)
FRAMING = (
    "full-bleed: colour and paper texture reach all four edges of the picture; NOT a vignette, no white or cream border, no frame, "
    "no margin, nothing fading out to bare paper at the edges"
)
DEFAULT_PALETTE = ("warm ochre", "sage green", "dusty blue", "soft coral", "cream")


def _named(name: str, text: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.IGNORECASE) is not None


def key_of(name: Any) -> str:
    """A looks-attribute's name in its one canonical spelling (``Hair Colour`` and ``hair_color`` are both ``hair``)."""
    text = re.sub(r"[^a-z0-9]+", "_", clean(name, 40).lower()).strip("_")
    return _ALIASES.get(text, text)


def anchors_of(raw: Any, *, value_limit: int = 140) -> dict[str, str]:
    """A dictionary of looks, cleaned: canonical names, short plain texts, no empty value."""
    found: dict[str, str] = {}
    if isinstance(raw, dict):
        for name, value in list(raw.items())[: MAX_ANCHORS * 2]:
            key, text = key_of(name), clean(value if isinstance(value, str) else None, value_limit)
            if key and text and not _EMPTY.match(text) and key not in found:
                found[key] = text
    return found


@dataclass
class Figure:
    """One character as every page will be told about them."""

    character_id: str
    name: str
    kind: str
    age: int | None
    anchors: dict[str, str]
    sources: dict[str, str]  # attribute -> "task" | "reference_photo" | "story_plan"
    contextual: tuple[str, ...] = CONTEXTUAL
    references: tuple[str, ...] = ()

    def line(self) -> str:
        who = f"{self.name} ({self.kind}{f', {self.age} years old' if self.age is not None else ''})"
        looks = "; ".join(f"{k.replace('_', ' ')}: {v}" for k, v in self.anchors.items())
        return f"{who}: {looks}" if looks else who


@dataclass
class Bible:
    figures: list[Figure]
    palette: tuple[str, ...] = DEFAULT_PALETTE
    light: str = ""
    mood: str = ""
    # recurring characters that are not the task's: name -> fixed looks
    supporting: dict[str, str] = field(default_factory=dict)

    def characters_text(self, only_in: str | None = None) -> str:
        """The characters and their looks, one per line. With ``only_in`` (a scene), only those the scene names: a scene that names nobody
        gives ``none``, so that a critic does not call a picture of a river wrong for lacking people the scene never put in it."""
        lines = [f"- {f.line()}" for f in self.figures if only_in is None or _named(f.name, only_in)]
        lines += [
            f"- {name} (a recurring character): {looks}"
            for name, looks in self.supporting.items()
            if only_in is None or _named(name, only_in)
        ]
        return "\n".join(lines) if lines or only_in is None else "none"

    def style_text(self) -> str:
        parts = [
            f"Medium: {MEDIUM}.",
            f"Framing: {FRAMING}.",
            f"Palette (the same on every page): {', '.join(self.palette)}.",
        ]
        if self.light:
            parts.append(f"Light: {self.light}.")
        if self.mood:
            parts.append(f"Mood: {self.mood}.")
        return " ".join(parts)

    def manifest_characters(self) -> list[dict[str, Any]]:
        return [
            {
                "character_id": f.character_id,
                "name": f.name,
                "character_type": f.kind,
                "reference_asset_ids": list(f.references),
                "identity_anchors": dict(f.anchors),
                "invariant_attributes": sorted(f.anchors),
                "contextual_attributes": list(f.contextual),
                "anchor_sources": dict(f.sources),
            }
            for f in self.figures
        ]

    def manifest_style(self) -> dict[str, Any]:
        return {
            "medium": MEDIUM,
            "framing": FRAMING,
            "palette": list(self.palette),
            "light": self.light,
            "mood": self.mood,
            "paper": "cold-press watercolor paper, visible grain",
            "line": "soft loose pencil-like linework, no heavy black outlines",
        }


def _plan_entries(plan: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    entries = plan.get("character_bible") if isinstance(plan, dict) else None
    found: dict[str, dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("character_id"), str):
            found[entry["character_id"]] = entry
    return found


def _listing(value: Any, count: int, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(t for t in (clean(v, limit) for v in value[:count]) if t)


def figure_for(character: Character, photo: dict[str, str] | None, entry: dict[str, Any] | None) -> Figure:
    """Merge the three sources for one character: the task's words win, then the photo, then the planner."""
    merged: dict[str, str] = {}
    sources: dict[str, str] = {}
    for source, looks in (
        ("task", anchors_of(character.anchors)),
        ("reference_photo", photo or {}),
        ("story_plan", anchors_of((entry or {}).get("anchors"))),
    ):
        for key, value in looks.items():
            if key not in merged and len(merged) < MAX_ANCHORS:
                merged[key], sources[key] = value, source
    # attribute names ("pose", "expression"), not sentences: a planner sometimes writes a biography here
    contextual = tuple(t for t in _listing((entry or {}).get("contextual"), 8, 40) if len(t.split()) <= 3) or CONTEXTUAL
    return Figure(
        character.character_id,
        character.name,
        character.kind,
        character.age,
        merged,
        sources,
        contextual,
        character.reference_asset_ids,
    )


def build(task: Task, photos: dict[str, dict[str, str]], plan: dict[str, Any] | None = None) -> Bible:
    """The bibles for a task, with what the photos showed (character id -> looks) and, once there is one, the story plan."""
    entries = _plan_entries(plan)
    figures = [figure_for(c, photos.get(c.character_id), entries.get(c.character_id)) for c in task.characters]
    style = plan.get("style_bible") if isinstance(plan, dict) and isinstance(plan.get("style_bible"), dict) else {}
    palette = _listing(style.get("palette"), 6, 40)
    return Bible(
        figures,
        palette if len(palette) >= 3 else DEFAULT_PALETTE,
        clean(style.get("light"), 160),
        clean(style.get("mood"), 120),
        _supporting(plan, {f.name.casefold() for f in figures}),
    )


def _supporting(plan: dict[str, Any] | None, taken: set[str]) -> dict[str, str]:
    """The recurring characters the planner added (a keeper, a grandmother, a hedgehog), so that they too look the same on every page."""
    entries = plan.get("supporting_characters") if isinstance(plan, dict) else None
    found: dict[str, str] = {}
    for entry in (entries if isinstance(entries, list) else [])[:4]:
        if not isinstance(entry, dict):
            continue
        name = clean(entry.get("name"), 60)
        looks = anchors_of(entry.get("looks") or entry.get("anchors"))
        if name and looks and name.casefold() not in taken and name not in found:
            found[name] = "; ".join(f"{k.replace('_', ' ')}: {v}" for k, v in looks.items())
    return found
