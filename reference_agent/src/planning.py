"""Deciding what may be spent: the money and the time that are left, and who has first claim on them.

The rule of the whole agent in one sentence: **every picture the book needs comes first; everything else (a photo analysis, a critic, a
repair, the cross-page review) is spent only from what is left over.** The platform's gateway already refuses a call that does not fit the
budget, but it refuses the LAST call, whichever it is; this class makes sure that when the money is short it is the optional one.

* **Money.** The platform's ledger is the only authority (``X-Tisney-Budget-Remaining-USD``, charged plus held). What a kind of call costs is
  learned from that ledger (``Limits.price_of``), with a guess until the first one was seen alone. An optional call is allowed only if,
  after paying for it, what remains still covers every picture that has not been started, with a margin. Optional calls in flight are
  counted too (``claimed``), so that several workers cannot each find room for a call that together they cannot afford.
* **Time.** The same, in seconds: an optional step is allowed only if the pictures still to come, drawn ``workers`` at a time, would still
  finish before the deadline with a margin. When the headers say nothing, nothing optional is spent: the agent will not guess its way past a
  budget it cannot see.

A refusal here is not an error: the caller simply skips the optional step and the book goes on, a little less polished and never late.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from decimal import Decimal

from src import config
from src.limits import Limits
from src.logs import log


@dataclass
class Claim:
    """Room found for an optional call; release it when the call is over (its real cost is then in the ledger's numbers)."""

    planner: Planner
    amount: Decimal

    def release(self) -> None:
        self.planner._release(self.amount)

    def __enter__(self) -> Claim:
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class Planner:
    def __init__(self, limits: Limits, *, pictures: int, enabled: bool = True) -> None:
        self._limits = limits
        self._lock = threading.Lock()
        self._pending = pictures  # pictures not yet started: the book's first claim on the budget
        self._workers = 1
        self._claimed = Decimal(0)
        self._enabled = enabled
        self._told: set[str] = set()

    # ------------------------------------------------------------------------------------ the book
    def set_workers(self, workers: int) -> None:
        with self._lock:
            self._workers = max(1, workers)

    def picture_started(self) -> None:
        with self._lock:
            self._pending = max(0, self._pending - 1)

    @property
    def pending(self) -> int:
        with self._lock:
            return self._pending

    # ------------------------------------------------------------------------------------ prices
    def price(self, kind: str) -> Decimal:
        """What a call of ``kind`` costs: what the platform charged for the last ones, else a guess that errs high."""
        if kind in ("image", "edit"):
            seen = [p for p in (self._limits.price_of("image"), self._limits.price_of("edit")) if p is not None]
            if seen:
                return max(seen)
        else:
            observed = self._limits.price_of(kind)
            if observed is not None:
                return observed
        return Decimal(str(config.ASSUMED_PRICES[kind]))

    def seconds(self, kind: str) -> float:
        """How long a call of ``kind`` takes: the slowest of the last ones, else a guess."""
        if kind in ("image", "edit"):
            seen = [s for s in (self._limits.seconds_of("image"), self._limits.seconds_of("edit")) if s is not None]
            if seen:
                return max(seen)
        else:
            observed = self._limits.seconds_of(kind)
            if observed is not None:
                return observed
        return config.ASSUMED_SECONDS[kind]

    def reserve(self) -> Decimal:
        """What the pictures not yet started will cost, with a margin."""
        return self.price("image") * self.pending * Decimal(str(config.RESERVE_MARGIN))

    # ----------------------------------------------------------------------------------- the rule
    def try_claim(self, kinds: tuple[str, ...], why: str) -> Claim | None:
        """Room for one optional step made of calls of ``kinds`` (in order), or ``None`` with the reason logged once. Money, then time."""
        reason = self._refusal(kinds)
        if reason:
            self._say(why, reason)
            return None
        cost = sum((self.price(k) for k in kinds), Decimal(0)) * Decimal(str(config.OPTIONAL_MARGIN))
        with self._lock:
            self._claimed += cost
        return Claim(self, cost)

    def _release(self, amount: Decimal) -> None:
        with self._lock:
            self._claimed = max(Decimal(0), self._claimed - amount)

    def _refusal(self, kinds: tuple[str, ...]) -> str:
        if not self._enabled:
            return "switched off"
        remaining = self._limits.remaining
        if remaining is None and self._limits.calls == 0:
            remaining = self._limits.budget_usd  # nothing has been spent: the run's ledger starts at zero
        if remaining is None:
            return "no spend headers"  # the ledger has not said what is left: nothing optional is spent blind
        with self._lock:
            claimed = self._claimed
        cost = sum((self.price(k) for k in kinds), Decimal(0)) * Decimal(str(config.OPTIONAL_MARGIN))
        if remaining - claimed - cost < self.reserve():
            return "budget"
        needed = self.pending_seconds() + sum(self.seconds(k) for k in kinds) + config.OPTIONAL_TIME_MARGIN_SECONDS
        if self._limits.seconds_left() < needed:
            return "time"
        return ""

    def pending_seconds(self) -> float:
        """How long the pictures not yet started will take, ``workers`` at a time, with a margin (and their uploads)."""
        with self._lock:
            pending, workers = self._pending, self._workers
        rounds = math.ceil(pending / workers) if pending else 0
        return rounds * (self.seconds("image") + config.UPLOAD_SECONDS_GUESS) * config.TIME_MARGIN

    def _say(self, why: str, reason: str) -> None:
        key = f"{why}:{reason}"
        with self._lock:
            if key in self._told:
                return
            self._told.add(key)
        log("planning.skipped", step=why, reason=reason, pending=self.pending)
