"""Who has first claim on the money and the time: the pictures the book needs come first, everything else is paid from what is left."""

from __future__ import annotations

import time
from decimal import Decimal

import pytest
from src import config
from src.limits import Limits
from src.planning import Planner


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def limits(budget: str = "1.20", deadline: float = 900, clock: Clock | None = None) -> Limits:
    return Limits(budget_usd=Decimal(budget), deadline_seconds=deadline, clock=clock or Clock(), sleep=lambda _: None)


def seen(lim: Limits, kind: str, price: str, remaining: str, seconds: float = 10.0, clock: Clock | None = None) -> None:
    """Make the limits see one call of ``kind`` that cost ``price`` alone and left ``remaining``."""
    flight = lim.begin_call()
    if clock is not None:
        clock.now += seconds
    spent = Decimal(lim.budget_usd) - Decimal(remaining)
    lim.end_call(flight, kind, spent, Decimal(remaining), answered=True, ok=True)


def test_before_anything_is_known_a_guess_that_errs_high_stands_in_for_each_price() -> None:
    planner = Planner(limits(), pictures=5)

    assert (
        planner.price("image") == Decimal("0.06")
        and planner.price("vision") == Decimal("0.005")
        and planner.price("edit") == Decimal("0.06")
    )
    assert planner.seconds("image") == 60.0 and planner.seconds("vision") == 25.0


def test_the_ledger_replaces_the_guess_and_a_picture_price_is_the_dearest_of_a_generation_and_an_edit() -> None:
    lim = limits()
    planner = Planner(lim, pictures=5)
    seen(lim, "image", "0.04", "1.16")
    seen(lim, "vision", "0.0001", "1.1599")
    flight = lim.begin_call()
    lim.end_call(
        flight, "edit", Decimal("0.0902"), Decimal("1.1098"), answered=True, ok=True
    )  # an edit that cost 0.0501

    assert planner.price("vision") == Decimal("0.0001") and planner.price("image") == Decimal("0.0501")


def test_the_reserve_is_what_the_pictures_not_yet_started_will_cost_with_a_margin() -> None:
    lim = limits()
    planner = Planner(lim, pictures=4)
    seen(lim, "image", "0.04", "1.16")

    assert planner.reserve() == Decimal("0.04") * 4 * Decimal(str(config.RESERVE_MARGIN))
    planner.picture_started()
    assert planner.pending == 3 and planner.reserve() == Decimal("0.04") * 3 * Decimal(str(config.RESERVE_MARGIN))
    for _ in range(10):
        planner.picture_started()
    assert planner.pending == 0 and planner.reserve() == 0


def test_an_optional_call_is_allowed_while_the_pictures_to_come_are_covered() -> None:
    lim = limits()
    planner = Planner(lim, pictures=4)
    seen(lim, "image", "0.04", "1.16")

    claim = planner.try_claim(("vision",), "critic")

    assert claim is not None
    claim.release()


def test_an_optional_call_is_refused_when_it_would_eat_into_the_pictures_to_come() -> None:
    lim = limits("0.25")
    planner = Planner(lim, pictures=4)
    seen(lim, "image", "0.04", "0.21")  # 0.21 left; four more pictures need 0.04 * 4 * 1.5 = 0.24

    assert planner.try_claim(("vision",), "critic") is None
    assert planner.try_claim(("image", "vision"), "repair") is None


def test_the_last_pictures_leave_more_room_and_then_a_repair_fits() -> None:
    lim = limits("0.25")
    planner = Planner(lim, pictures=4)
    seen(lim, "image", "0.04", "0.21")
    for _ in range(3):
        planner.picture_started()  # one picture left: it needs 0.06

    assert planner.try_claim(("image", "vision"), "repair") is not None  # 0.21 - (0.04 + 0.0001) * 1.5 = 0.149 > 0.06


def test_what_other_optional_calls_have_claimed_is_not_available_twice() -> None:
    lim = limits("0.40")
    planner = Planner(lim, pictures=3)
    seen(lim, "image", "0.04", "0.36")  # reserve for 3 pictures: 0.18; room for optional calls: 0.18

    first = planner.try_claim(("image", "vision"), "repair")  # costs 0.04 * 1.5 + a little
    second = planner.try_claim(("image", "vision"), "repair")
    third = planner.try_claim(("image", "vision"), "repair")
    assert first is not None and second is not None and third is None  # the third has no room left beside the first two
    first.release()
    assert planner.try_claim(("image", "vision"), "repair") is not None  # a released claim is room again


def test_a_claim_is_a_context_manager_that_releases_itself() -> None:
    lim = limits("0.40")
    planner = Planner(lim, pictures=3)
    seen(lim, "image", "0.04", "0.36")

    claim = planner.try_claim(("image",), "repair")
    assert claim is not None
    with claim:
        pass
    again = [planner.try_claim(("image",), "repair") for _ in range(3)]

    assert sum(c is not None for c in again) >= 2


def test_nothing_optional_is_spent_blind() -> None:
    lim = limits()
    planner = Planner(lim, pictures=3)
    lim.note(None, None)  # a call has been made and the gateway sent no headers at all

    assert planner.try_claim(("vision",), "critic") is None


def test_at_the_very_start_the_whole_budget_is_what_is_left() -> None:
    planner = Planner(limits("1.20"), pictures=3)

    assert planner.try_claim(("vision",), "photo") is not None
    assert (
        Planner(limits("0.10"), pictures=3).try_claim(("vision",), "photo") is None
    )  # three pictures would not fit beside it


def test_a_planner_that_is_switched_off_allows_nothing() -> None:
    lim = limits()
    seen(lim, "image", "0.04", "1.16")

    assert Planner(lim, pictures=1, enabled=False).try_claim(("vision",), "critic") is None


def test_time_is_protected_like_money() -> None:
    clock = Clock()
    lim = limits("1.20", deadline=400, clock=clock)
    planner = Planner(lim, pictures=4)
    planner.set_workers(3)
    seen(lim, "image", "0.04", "1.16", seconds=60, clock=clock)
    # 4 pictures, 3 at a time: 2 rounds of (60 s + upload) with a margin must still fit beside the critic

    assert planner.try_claim(("vision",), "critic") is not None
    clock.now += 250  # time has gone: not enough is left for what is still to come
    assert planner.try_claim(("vision",), "critic") is None


def test_the_time_the_pictures_need_shrinks_with_more_workers() -> None:
    lim = limits()
    planner = Planner(lim, pictures=9)
    lim.begin_call(), lim.end_call(lim.begin_call(), "image", Decimal("0.04"), Decimal("1.16"), answered=True, ok=True)

    one = planner.pending_seconds()
    planner.set_workers(3)

    assert planner.pending_seconds() < one / 2


def test_why_a_step_was_skipped_is_said_once(capsys: pytest.CaptureFixture[str]) -> None:
    lim = limits("0.05")
    planner = Planner(lim, pictures=4)
    seen(lim, "image", "0.04", "0.01")

    for _ in range(5):
        planner.try_claim(("vision",), "critic")

    assert capsys.readouterr().err.count('"event": "planning.skipped"') == 1


def test_stopping_wakes_a_waiter() -> None:
    lim = limits()
    lim.begin_call()
    started = time.monotonic()
    lim.stop()

    lim.wait_quiet(10)

    assert time.monotonic() - started < 1
