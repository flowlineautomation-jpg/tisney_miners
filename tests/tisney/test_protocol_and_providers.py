import json

import pytest

from tests.tisney.helpers import make_task, write_honest_submission
from tisney.protocol import (
    ProtocolError,
    book_digest,
    canonical_json,
    parse_book_task,
    parse_submission,
)
from tisney.providers import (
    ProviderKeyError,
    detect_provider,
    fingerprint,
    require_allowed_provider,
)


# ------------------------------------------------------------------------------- tasks
def test_parse_task_ignores_unknown_fields_and_defaults_problem_id() -> None:
    task = make_task()
    raw = task.model_dump(mode="json")
    raw["unexpected_field"] = {"a": 1}
    raw["problem_id"] = ""

    parsed = parse_book_task(raw)

    assert parsed.problem_id == parsed.task_id == "WC-01"


def test_default_allowed_providers_are_openrouter_and_chutes() -> None:
    assert make_task().generation_policy.allowed_provider_ids == ["openrouter", "chutes"]


def test_parse_task_accepts_a_json_string() -> None:
    parsed = parse_book_task(json.dumps(make_task().model_dump(mode="json")))

    assert parsed.task_id == "WC-01"


def test_invalid_task_lists_every_problem_with_its_field_path() -> None:
    raw = make_task().model_dump(mode="json")
    del raw["characters"]
    del raw["generation_policy"]

    with pytest.raises(ProtocolError) as caught:
        parse_book_task(raw)

    problems = " | ".join(caught.value.problems)
    assert "characters" in problems and "generation_policy" in problems
    assert len(caught.value.problems) == 2


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda raw: raw["book_spec"].update(required_page_count=99), "required_page_count is 99"),
        (
            lambda raw: raw["book_spec"]["page_order"].append(dict(raw["book_spec"]["page_order"][0])),
            "duplicate page_id",
        ),
        (lambda raw: raw["characters"].append(dict(raw["characters"][0])), "duplicate character_id"),
        (lambda raw: raw["book_spec"].update(page_order=[], required_page_count=None), "at least one page"),
    ],
)
def test_task_inventory_rules(mutate, expected) -> None:
    raw = make_task().model_dump(mode="json")
    mutate(raw)

    with pytest.raises(ProtocolError, match=expected):
        parse_book_task(raw)


def test_task_must_be_json_object() -> None:
    with pytest.raises(ProtocolError, match="not valid JSON"):
        parse_book_task("{not json")
    with pytest.raises(ProtocolError, match="must be an object"):
        parse_book_task("[1, 2]")


# --------------------------------------------------------------------------- submissions
def test_honest_submission_parses(tmp_path) -> None:
    task = make_task()
    parsed = parse_submission(write_honest_submission(task, tmp_path))

    assert parsed.status == "ok" and parsed.book is not None
    assert [p.page_id for p in parsed.book.pages] == [s.page_id for s in task.book_spec.page_order]
    assert parsed.book.pages[0].text.endswith("Adventure")


def test_ok_submission_requires_a_book_and_failed_requires_an_error() -> None:
    with pytest.raises(ProtocolError, match="no book"):
        parse_submission({"status": "ok"})
    with pytest.raises(ProtocolError, match="no error object"):
        parse_submission({"status": "failed"})

    failed = parse_submission({"status": "failed", "error": {"code": 1070, "message": "budget ran out"}})
    assert failed.error is not None and failed.error.code == 1070


def test_submission_problems_name_the_exact_field(tmp_path) -> None:
    raw = write_honest_submission(make_task(), tmp_path)
    del raw["book"]["pages"][1]["page_number"]

    with pytest.raises(ProtocolError) as caught:
        parse_submission(raw)

    assert any("book.pages.1.page_number" in problem for problem in caught.value.problems)


def test_digest_is_stable_under_key_order() -> None:
    first = {"b": 1, "a": [1, 2, {"y": 1, "x": 2}]}
    second = {"a": [1, 2, {"x": 2, "y": 1}], "b": 1}

    assert canonical_json(first) == canonical_json(second)
    assert book_digest(first) == book_digest(second)
    assert book_digest(first).startswith("sha256:")
    assert book_digest(first) != book_digest({"b": 2})


# ------------------------------------------------------------------------------ providers
@pytest.mark.parametrize(
    ("key", "provider"),
    [
        ("sk-or-v1-abc123", "openrouter"),
        ("cpk_abc123", "chutes"),
        ("sk-proj-abc123", "openai"),
        ("sk-svcacct-abc123", "openai"),
        ("sk-ant-abc123", "anthropic"),
        ("sk-abc123", "openai"),
        ("  sk-or-v1-padded  ", "openrouter"),
    ],
)
def test_detect_provider_uses_the_longest_matching_prefix(key, provider) -> None:
    assert detect_provider(key) == provider


@pytest.mark.parametrize("key", ["", "hello-world", "or-v1-missing-sk"])
def test_unknown_prefix_is_not_defaulted_to_a_provider(key) -> None:
    assert detect_provider(key) is None
    with pytest.raises(ProviderKeyError) as caught:
        require_allowed_provider(key)
    assert caught.value.reason == "unknown_key_prefix"


def test_only_allowed_providers_are_accepted() -> None:
    assert require_allowed_provider("sk-or-v1-x") == "openrouter"
    assert require_allowed_provider("cpk_x") == "chutes"
    with pytest.raises(ProviderKeyError) as caught:
        require_allowed_provider("sk-proj-x")
    assert caught.value.reason == "provider_not_allowed"
    assert "openai" in str(caught.value) and "openrouter" in str(caught.value)


def test_fingerprint_does_not_reveal_the_key() -> None:
    label = fingerprint("sk-or-v1-supersecret")

    assert len(label) == 8
    assert "supersecret" not in label
    assert label == fingerprint("sk-or-v1-supersecret") != fingerprint("sk-or-v1-other")
