"""What a children's book of a given age and language looks like, as rules a plan can be checked against without a model.

The judge scores "text and age quality" and the whole book's "pacing"; a model asked for a story for three-year-olds will, left alone,
write for nine-year-olds. So the brief tells the planner how long a page is and how plain its words are (:func:`writing_profile`), and the
plan is measured against the same numbers afterwards (:func:`length_problems`). The language is checked the same cheap way
(:func:`language_problem`): a book in Spanish that came back in English is a failed page for every page, and it is easy to see.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: languages written without spaces between words: length is counted in characters instead
_UNSPACED = {"zh", "ja", "th", "km", "lo", "my"}
#: languages whose words do not use the Latin alphabet (an English reply is then easy to see)
_NON_LATIN = {
    "ru",
    "uk",
    "bg",
    "sr",
    "mk",
    "be",
    "el",
    "ar",
    "fa",
    "ur",
    "he",
    "hi",
    "bn",
    "ta",
    "te",
    "mr",
    "ne",
    "ko",
} | _UNSPACED
_LATIN = {
    "es",
    "fr",
    "de",
    "it",
    "pt",
    "nl",
    "sv",
    "da",
    "no",
    "nb",
    "pl",
    "tr",
    "ro",
    "ca",
    "id",
    "ms",
    "cs",
    "hu",
    "fi",
    "sk",
}
_ENGLISH_WORDS = frozenset(
    "the and was were with her his she he they their that this for from had have said into over then when would could".split()
)
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


@dataclass(frozen=True)
class Profile:
    """How a page of text should read for an age band."""

    low: int  # words per page, the usual range
    high: int
    sentence: int  # the longest sentence, in words
    vocabulary: str

    @property
    def limit(self) -> int:
        """A page longer than this is a problem (the usual range is a target, not a wall)."""
        return int(self.high * 1.6)


_TIERS = (
    (2, Profile(6, 16, 6, "the very simplest everyday words, repetition, rhythm, sounds; one idea per page")),
    (
        5,
        Profile(
            15,
            40,
            10,
            "simple, concrete words a preschooler knows; short sentences; warmth, repetition and gentle rhythm",
        ),
    ),
    (8, Profile(30, 75, 14, "plain words with a few new ones explained by the picture; lively verbs; simple dialogue")),
    (12, Profile(60, 130, 20, "richer vocabulary, humour, inner feelings, short paragraphs; still clear and concrete")),
    (99, Profile(90, 190, 26, "natural, varied prose for a young reader; no childish simplification")),
)
_WORDS_FOR_BAND = {
    "toddler": 2,
    "baby": 2,
    "infant": 2,
    "preschool": 5,
    "kindergarten": 5,
    "early": 8,
    "reader": 8,
    "teen": 15,
}


def writing_profile(age_band: str) -> Profile:
    """The reading profile of an age band such as ``"3-5"``, ``"ages 6 to 8"`` or ``"toddler"``; a band nobody can read gets the middle one."""
    numbers = [int(n) for n in re.findall(r"\d{1,2}", age_band)[:2]]
    if numbers:
        top = max(numbers)
    else:
        top = next((v for word, v in _WORDS_FOR_BAND.items() if word in age_band.lower()), 6)
    return next(profile for limit, profile in _TIERS if top <= limit)


def base_language(language: str) -> str:
    return re.split(r"[-_]", language.strip().lower(), maxsplit=1)[0]


def size_of(text: str, language: str) -> int:
    """The length of a text in the unit of its language: words, or half-characters for languages written without spaces."""
    if base_language(language) in _UNSPACED:
        return len(re.sub(r"\s", "", text)) // 2
    return len(text.split())


def length_problems(pages: list[tuple[str, str]], profile: Profile, language: str) -> list[str]:
    """``pages`` is ``[(page_id, text)]`` of the story pages. Pages far longer than the age band reads, and a book that is long (or, on
    average, much too short) for it."""
    problems = [
        f"{page_id}: the text has {size_of(text, language)} words; for this age band keep a page to about {profile.low}-{profile.high} words"
        for page_id, text in pages
        if size_of(text, language) > profile.limit
    ]
    if pages and not problems:
        average = sum(size_of(text, language) for _, text in pages) / len(pages)
        if average > profile.high * 1.25:
            problems.append(
                f"the pages average {average:.0f} words; for this age band keep a page to about {profile.low}-{profile.high} words"
            )
        elif average < profile.low * 0.6:
            problems.append(
                f"the pages average only {average:.0f} words; for this age band write about {profile.low}-{profile.high} words a page"
            )
    return problems


def language_problem(text: str, language: str) -> str:
    """A problem if ``text`` is plainly not in ``language`` (only the cases that are easy to see: English where it is not wanted)."""
    base = base_language(language)
    if base == "en" or not base:
        return ""
    words = _WORD.findall(text)
    if len(words) < 12:
        return ""
    if base in _NON_LATIN:
        ascii_share = sum(1 for w in words if w.isascii()) / len(words)
        if ascii_share > 0.5:
            return f"the text is not written in the book's language ({language}) but mostly in the Latin alphabet"
    elif base in _LATIN:
        english = sum(1 for w in words if w.lower() in _ENGLISH_WORDS) / len(words)
        if english > 0.2:
            return f"the text is in English, but the book's language is {language}"
    return ""


def skips_name_check(language: str) -> bool:
    """A character's name is kept as the task gives it, except in a language with another alphabet, where it is naturally respelled."""
    return base_language(language) in _NON_LATIN
