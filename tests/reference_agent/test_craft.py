"""What a book for an age and a language looks like, as rules a plan can be checked against."""

from __future__ import annotations

import pytest
from src import craft


@pytest.mark.parametrize(
    ("band", "high"),
    [
        ("0-2", 16),
        ("toddler", 16),
        ("3-5", 40),
        ("ages 3 to 5", 40),
        ("4–6", 75),  # an en dash: the upper number decides
        ("preschool", 40),
        ("6-8", 75),
        ("early readers", 75),
        ("9-12", 130),
        ("13+", 190),
        ("", 75),  # nobody can read this: the middle profile
        ("all ages", 75),
        ("🧸" * 50, 75),
    ],
)
def test_an_age_band_gives_the_reading_profile_of_its_upper_age(band: str, high: int) -> None:
    assert craft.writing_profile(band).high == high


def test_a_younger_profile_is_shorter_and_simpler_than_an_older_one() -> None:
    young, old = craft.writing_profile("3-5"), craft.writing_profile("9-12")

    assert young.high < old.high and young.sentence < old.sentence and young.limit == int(young.high * 1.6)


def test_pages_far_longer_than_the_age_band_reads_are_listed() -> None:
    profile = craft.writing_profile("3-5")
    pages = [("page_002", "A short line."), ("page_003", "word " * 200)]

    problems = craft.length_problems(pages, profile, "en")

    assert len(problems) == 1 and problems[0].startswith("page_003") and "about 15-40 words" in problems[0]


def test_a_book_that_is_long_on_average_is_listed_even_if_no_single_page_is_far_too_long() -> None:
    profile = craft.writing_profile("3-5")
    pages = [(f"page_{n:03d}", "word " * 55) for n in range(4)]  # each under the 1.6 limit, all over the 1.25 average

    problems = craft.length_problems(pages, profile, "en")

    assert len(problems) == 1 and "average" in problems[0]
    assert craft.length_problems([("p", "word " * 30)], profile, "en") == []
    assert craft.length_problems([], profile, "en") == []


def test_a_book_that_is_far_too_thin_for_the_age_band_is_listed_but_one_short_page_is_not() -> None:
    profile = craft.writing_profile("6-8")  # 30-75 words a page
    thin = [(f"page_{n:03d}", "A short line of text.") for n in range(4)]

    problems = craft.length_problems(thin, profile, "en")

    assert len(problems) == 1 and "average only 5 words" in problems[0] and "30-75" in problems[0]
    mixed = thin[:1] + [(f"page_{n:03d}", "word " * 45) for n in range(1, 4)]
    assert craft.length_problems(mixed, profile, "en") == []  # a punchy page among fuller ones is style, not a flaw


def test_a_language_written_without_spaces_is_measured_in_characters() -> None:
    assert (
        craft.size_of("你" * 40, "zh") == 20
        and craft.size_of("a b c d", "en") == 4
        and craft.size_of("你好 你好", "zh-CN") == 2
    )


@pytest.mark.parametrize(
    ("text", "language", "wrong"),
    [
        ("Lucía visitó el viejo faro. El guardián le sonrió y subieron juntos las escaleras del faro.", "es", False),
        (
            "Lucía climbed the old lighthouse. The keeper smiled at her and they went up the stairs together.",
            "es",
            True,
        ),
        (
            "Lucía climbed the old lighthouse. The keeper smiled at her and they went up the stairs together.",
            "en",
            False,
        ),
        (
            "Lucía climbed the old lighthouse. The keeper smiled at her and they went up the stairs together.",
            "es-MX",
            True,
        ),
        (
            "Лиза поднялась на старый маяк, и смотритель улыбнулся ей, когда они вместе шли вверх по лестнице.",
            "ru",
            False,
        ),
        (
            "Lisa climbed the old lighthouse and the keeper smiled at her as they went up the stairs together.",
            "ru",
            True,
        ),
        (
            "Lisa climbed the old lighthouse and the keeper smiled at her as they went up the stairs together.",
            "ko",
            True,
        ),
        ("太郎は古い灯台に登りました。守り人は笑って、二人で階段を上りました。とても楽しい一日でした。", "ja", False),
        ("Short.", "es", False),  # too short to judge
        ("", "es", False),
        (
            "anything at all, long enough to be judged as a text of a good many words indeed",
            "xx",
            False,
        ),  # an unknown language
    ],
)
def test_a_book_in_the_wrong_language_is_found_when_it_is_easy_to_see(text: str, language: str, wrong: bool) -> None:
    assert bool(craft.language_problem(text, language)) is wrong


def test_the_name_check_is_skipped_only_where_a_name_is_naturally_respelled() -> None:
    assert craft.skips_name_check("ru") and craft.skips_name_check("zh-Hans") and craft.skips_name_check("ko")
    assert not craft.skips_name_check("es") and not craft.skips_name_check("en-GB") and not craft.skips_name_check("")


def test_a_language_tag_is_reduced_to_its_language() -> None:
    assert [craft.base_language(t) for t in ("en", "EN-gb", "pt_BR", " es ", "")] == ["en", "en", "pt", "es", ""]
