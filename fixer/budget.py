"""The run's money limit: one budget shared by every Claude call (Orchestrator, Fixers, Reviewer, retries).

How it works:
    - every API call goes through BUDGET.call(model, send)
    - before the call: estimate what it will cost (1.5x the average call so far) and reserve it.
      If what is spent + what running calls reserved + this estimate would go over the limit,
      raise BudgetExceeded instead of calling. So parallel fixers can't all start a call at the
      last cent: the run stops just UNDER the limit (it is an estimate, so a very long call can
      still go a little over).
    - after the call: free the reservation and charge what the call really cost

hold_back(share) keeps part of the budget for later steps. release_hold() gives it back.
    - first fixes may spend up to 55%
    - first reviews up to 80%
    - the last 20% is only for second attempts (a rejected fix is made and reviewed again)
What a step does not use goes to the next one.

ticket(amount) sets money aside for one second attempt before it starts. Without it, several attempts
start together, spend the last money together, and all stop halfway: paid for, and nothing to show.

The agents already catch errors per task, so a reached budget turns the rest of the work into
"budget reached" results instead of new API calls. The fixes made before that still go on.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator

ESTIMATE_FACTOR = 1.5  # a call in a growing conversation usually costs more than the average one

# From the first real run: reviewing all fixes once cost about half as much as making them.
REVIEW_SHARE = 0.25  # first reviews
RETRY_SHARE = 0.20  # second attempts


class BudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, limit_usd: float | None = None) -> None:
        self.limit_usd = limit_usd  # None = no limit
        self.spent_usd = 0.0
        self.calls = 0
        self.reserved_usd = 0.0  # estimates of the calls running right now
        self.cap_usd: float | None = None  # lower limit for now (hold_back), None = the full limit
        self.stopped = False  # a call was refused
        self._lock = threading.Condition()  # fixers call from several threads at once
        self._tickets: list[_Ticket] = []  # second attempts running right now
        self._mine = threading.local()  # .ticket = the one this thread works on

    def _limit_now(self) -> float | None:
        if self.limit_usd is None:
            return None
        return self.limit_usd if self.cap_usd is None else min(self.limit_usd, self.cap_usd)

    def estimate(self) -> float:
        return ESTIMATE_FACTOR * self.spent_usd / self.calls if self.calls else 0.0

    def call(self, model: str, send: Callable[[], Any]) -> Any:
        """Run one API call (send) inside the budget. Returns its response."""
        with self._lock:
            limit = self._limit_now()
            est = self.estimate()
            mine: _Ticket | None = getattr(self._mine, "ticket", None)
            others = sum(t.left for t in self._tickets if t is not mine)  # promised to other attempts
            if limit is not None and (self.spent_usd >= limit
                                      or self.spent_usd + self.reserved_usd + others + est > limit):
                self.stopped = True
                what = "this step's share of the budget" if limit != self.limit_usd else "budget"
                raise BudgetExceeded(f"{what} reached: spent ${self.spent_usd:.4f} of ${limit:.2f} "
                                     f"(the next call, about ${est:.4f}, would go over)")
            self.reserved_usd += est
            from_ticket = min(mine.left, est) if mine else 0.0  # don't count the same money twice
            if mine:
                mine.left -= from_ticket
        cost = 0.0
        try:
            response = send()
            cost = self.charge(model, response.usage)
        finally:
            with self._lock:
                self.reserved_usd -= est
                if mine:
                    mine.left = max(0.0, mine.left + from_ticket - cost)
        return response

    @contextmanager
    def ticket(self, amount: float) -> Iterator[bool]:
        """Set `amount` aside for the calls this thread makes inside the block. Gives False if the money is
        not there: then don't start. Waits while other attempts run, as they may cost less than planned."""
        mine = _Ticket(amount)
        with self._lock:
            while not self._fits(amount):
                if not self._tickets:
                    self.stopped = True
                    mine = None
                    break
                self._lock.wait()
            if mine:
                self._tickets.append(mine)
        if mine is None:
            yield False
            return
        self._mine.ticket = mine
        try:
            yield True
        finally:
            self._mine.ticket = None
            with self._lock:
                self._tickets.remove(mine)
                self._lock.notify_all()

    def _fits(self, amount: float) -> bool:
        limit = self._limit_now()
        promised = sum(t.left for t in self._tickets)
        return limit is None or self.spent_usd + self.reserved_usd + promised + amount <= limit

    def check(self) -> None:
        """Raise if nothing more can be spent (for code that doesn't call the API itself)."""
        limit = self._limit_now()
        if limit is not None and self.spent_usd >= limit:
            self.stopped = True
            raise BudgetExceeded(f"budget reached: spent ${self.spent_usd:.4f} of ${limit:.2f}")

    def charge(self, model: str, api_usage: Any) -> float:
        """Add the cost of one API response. Returns that cost."""
        from .agent import Usage  # here, to avoid a circular import
        u = Usage()
        u.add(api_usage)
        cost = u.cost(model)
        with self._lock:
            self.spent_usd += cost
            self.calls += 1
        return cost

    def hold_back(self, share: float) -> None:
        """Let the steps that run now spend only (1 - share) of the limit."""
        self.cap_usd = None if self.limit_usd is None else self.limit_usd * (1 - share)

    def release_hold(self) -> None:
        self.cap_usd = None
        self.stopped = False  # the later steps start with the money that was kept for them

    @property
    def reached(self) -> bool:
        return self.limit_usd is not None and (self.stopped or self.spent_usd >= self.limit_usd)


class _Ticket:
    def __init__(self, left: float) -> None:
        self.left = left  # what this attempt may still spend of the money set aside for it


# One budget for the whole process. The pipeline runs every step in the same process,
# so setting the limit once covers them all.
BUDGET = Budget()


def set_limit(limit_usd: float | None) -> None:
    BUDGET.limit_usd = limit_usd
    BUDGET.spent_usd = 0.0
    BUDGET.calls = 0
    BUDGET.reserved_usd = 0.0
    BUDGET.cap_usd = None
    BUDGET.stopped = False
