"""Time and money for one task. The gateway enforces the real limits; this stops the agent cleanly before them.

* **Money.** The platform's own ledger is the only authority: every gateway answer says what the run has spent (charged plus held) and
  what is left, and the gateway refuses a call that could not be paid for (402 ``3010``) before the provider is touched. This class keeps
  the last numbers it was told, stops when nothing is left, and never works out a price of its own. Those numbers are the RUN's: a run may
  hold several tasks (screening does), so a task whose own budget cannot pay for a book is refused here, before anything is paid for.
* **Time.** The task's ``deadline_seconds`` counts from the platform's ``start``; this agent counts from the task's arrival and assumes
  the container took ``STARTUP_ALLOWANCE_SECONDS`` to come up, so it stops earlier than the platform and says so with a typed ``3020``
  instead of being killed.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from src import config
from src.errors import AgentFailure, Code


class Stopped(Exception):  # noqa: N818 (not an error: another worker failed first, and this one is told to give up quietly)
    """The task is already lost for another reason; nothing more is to be started."""


@dataclass(frozen=True)
class Flight:
    """A call in the air: what the run had spent when it left, and whether it left alone (only then is the price it makes its own)."""

    spent_before: Decimal | None
    alone: bool
    mark: int
    began: float
    first: bool = (
        False  # nothing had been heard yet, so ``spent_before`` is a zero that is only true of a run's first task
    )


class Limits:
    def __init__(
        self,
        *,
        budget_usd: Decimal,
        deadline_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] | None = None,
    ) -> None:
        self.budget_usd = budget_usd
        self._clock = clock
        self._deadline = clock() + float(deadline_seconds) - config.STARTUP_ALLOWANCE_SECONDS
        self._lock = threading.Lock()
        self._quiet = threading.Condition(self._lock)  # notified whenever a call ends
        self._stop = threading.Event()
        self._sleep = sleep or self._stop.wait  # by default a wait ends as soon as the task is stopped
        self._spent: Decimal | None = None
        self._remaining: Decimal | None = None
        self.calls = 0
        self._in_flight = 0
        self._started = 0
        self._prices: dict[str, deque[Decimal]] = defaultdict(lambda: deque(maxlen=3))
        self._seconds: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=3))

    # ------------------------------------------------------------------------------------------ time
    def seconds_left(self) -> float:
        return self._deadline - self._clock()

    def call_timeout(self, longest: float) -> float:
        """How long the next call may take: its usual longest, but never past the deadline."""
        return max(1.0, min(longest, self.seconds_left() - 1.0))

    def pause(self, seconds: float) -> None:
        """Wait before a call is repeated: never longer than a call could still be made in, and cut short when the task is stopped."""
        wait = max(0.0, min(seconds, config.MAX_RETRY_WAIT_SECONDS, self.seconds_left() - config.MIN_CALL_SECONDS))
        if wait:
            self._sleep(wait)

    def check_time(self, what: str, **detail: object) -> None:
        """Raises ``Stopped`` if the task is lost already, or the typed ``3020`` if there is no time to start ``what`` (money is not looked at)."""
        if self._stop.is_set():
            raise Stopped
        if self.seconds_left() < config.MIN_CALL_SECONDS:
            raise AgentFailure(
                Code.DEADLINE_EXCEEDED,
                f"The agent stopped before its deadline, about to start {what}.",
                operation=what,
                seconds_left=round(max(0.0, self.seconds_left()), 1),
                **detail,
            )

    # ------------------------------------------------------------------------------------- money
    @property
    def spent(self) -> Decimal | None:
        """What the platform says the run has spent (charged plus held); ``None`` until a gateway answer has said."""
        with self._lock:
            return self._spent

    @property
    def remaining(self) -> Decimal | None:
        with self._lock:
            return self._remaining

    def note(self, spent: Decimal | None, remaining: Decimal | None) -> None:
        """Take the gateway's latest numbers (the largest spend wins: answers can arrive out of order when calls overlap)."""
        with self._lock:
            self.calls += 1
            if spent is not None and (self._spent is None or spent >= self._spent):
                self._spent = spent
            if remaining is not None and (self._remaining is None or remaining <= self._remaining):
                self._remaining = remaining

    # ------------------------------------------------------------------------------- what calls cost
    def begin_call(self) -> Flight:
        """A call is about to leave. Counting them is how a price can be learned from the spend headers: when a call is the only one in the
        air from its start to its end, what the run's spend grew by is what the platform charged for it."""
        with self._lock:
            self._started += 1
            first = self.calls == 0
            before = Decimal(0) if first else self._spent
            flight = Flight(before, self._in_flight == 0, self._started, self._clock(), first)
            self._in_flight += 1
            return flight

    def end_call(
        self,
        flight: Flight,
        kind: str,
        spent: Decimal | None,
        remaining: Decimal | None,
        *,
        answered: bool,
        ok: bool = False,
    ) -> None:
        """The call is over. ``answered``: the gateway said something (its numbers are taken); ``ok``: it was a success (its price and
        duration are learned: a refusal is neither)."""
        with self._lock:
            self._in_flight -= 1
            self._quiet.notify_all()
        if not answered:
            return
        self.note(spent, remaining)
        if not ok:
            return
        with self._lock:
            alone = flight.alone and self._started == flight.mark
            if alone and spent is not None and flight.spent_before is not None and spent >= flight.spent_before:
                price = spent - flight.spent_before
                # In a later task of a run, the first answer's spend holds what the earlier tasks paid: it is taken for the price of this
                # call only if it is no more than the guess, which errs high.
                if not flight.first or price <= Decimal(str(config.ASSUMED_PRICES[kind])):
                    self._prices[kind].append(price)
            self._seconds[kind].append(self._clock() - flight.began)

    @property
    def in_flight(self) -> int:
        """How many calls of this task are in the air now."""
        with self._lock:
            return self._in_flight

    def wait_quiet(self, timeout: float) -> bool:
        """Wait until no call of this task is in the air (or the task is stopped, or ``timeout`` seconds pass); True if it ended that way.

        Why: the gateway holds back the most each call in flight could cost, so a call can be refused only because its neighbours hold
        the money; when they land, the hold is released and it may fit."""
        with self._quiet:
            return self._quiet.wait_for(lambda: self._in_flight == 0 or self._stop.is_set(), max(0.0, timeout))

    def price_of(self, kind: str) -> Decimal | None:
        """What the platform last charged for a call of ``kind`` (the dearest of the last three; ``None`` before any was seen alone)."""
        with self._lock:
            seen = self._prices.get(kind)
            return max(seen) if seen else None

    def seconds_of(self, kind: str) -> float | None:
        """How long a call of ``kind`` took (the slowest of the last three; ``None`` before any answered)."""
        with self._lock:
            seen = self._seconds.get(kind)
            return max(seen) if seen else None

    # --------------------------------------------------------------------------------------- guards
    def stop(self) -> None:
        self._stop.set()

    def require_book_budget(self) -> None:
        """Raises ``3010`` if the task's own budget is too small for any paid call (``config.MIN_BOOK_BUDGET_USD``). Called before the first
        one."""
        floor = Decimal(str(config.MIN_BOOK_BUDGET_USD))
        if self.budget_usd < floor:
            raise AgentFailure(
                Code.BUDGET_EXCEEDED,
                "The task's generation budget cannot pay for a book; nothing was spent.",
                budget_usd=str(self.budget_usd),
                minimum_usd=str(floor),
            )

    def before_call(self, what: str, **detail: object) -> None:
        """Called before every paid call: raises the typed failure that ends the task if there is no time or no money, or ``Stopped``."""
        self.check_time(what, **detail)
        with self._lock:
            remaining, spent = self._remaining, self._spent
        if self.budget_usd <= 0 or (remaining is not None and remaining <= 0):
            raise AgentFailure(
                Code.BUDGET_EXCEEDED,
                f"The generation budget is used up; the agent stopped before {what}.",
                operation=what,
                budget_usd=str(self.budget_usd),
                spent_usd=None if spent is None else str(spent),
                **detail,
            )

    def workers_for(self, jobs: int, cost_of_one: Decimal | None) -> int:
        """How many pictures to draw at the same time: one until the price of a picture is known, and never more than the money allows
        (every call in flight holds its largest possible cost, so too many at once would be refused for want of room)."""
        if jobs <= 1 or cost_of_one is None or cost_of_one <= 0:
            return 1
        with self._lock:
            remaining = self._remaining
        if remaining is None:
            return 1
        affordable = int(remaining // (cost_of_one * Decimal("1.5")))
        return max(1, min(config.IMAGE_WORKERS, jobs, affordable))
