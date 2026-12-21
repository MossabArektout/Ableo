"""The run's money limit: one budget shared by every Claude call (Orchestrator, Fixers, Reviewer, retries).

How it works:
    - every API call goes through BUDGET.call(model, send)
    - before the call: estimate what it will cost (1.5x the average call so far) and reserve it.
      If what is spent + what running calls reserved + this estimate would go over the limit,
      raise BudgetExceeded instead of calling. So parallel fixers can't all start a call at the
      last cent: the run stops just UNDER the limit (it is an estimate, so a very long call can
      still go a little over).
    - after the call: free the reservation and charge what the call really cost

hold_back(share) keeps part of the budget for later steps: the fixers may only spend the rest,
so the Reviewer and the Verifier's retries still have money. release_hold() gives it back.

The agents already catch errors per task, so a reached budget turns the rest of the work into
"budget reached" results instead of new API calls. The fixes made before that still go on.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

ESTIMATE_FACTOR = 1.5  # a call in a growing conversation usually costs more than the average one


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
        self._lock = threading.Lock()  # fixers call from several threads at once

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
            if limit is not None and (self.spent_usd >= limit
                                      or self.spent_usd + self.reserved_usd + est > limit):
                self.stopped = True
                what = "the fixers' share of the budget" if limit != self.limit_usd else "budget"
                raise BudgetExceeded(f"{what} reached: spent ${self.spent_usd:.4f} of ${limit:.2f} "
                                     f"(the next call, about ${est:.4f}, would go over)")
            self.reserved_usd += est
        try:
            response = send()
        finally:
            with self._lock:
                self.reserved_usd -= est
        self.charge(model, response.usage)
        return response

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
