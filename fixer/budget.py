"""The run's money limit: one budget shared by every Claude call (Orchestrator, Fixers, Reviewer, retries).

How it works:
    - before each API call, check()   -> raises BudgetExceeded once the limit is reached
    - after each API call,  charge()  -> adds what that call cost

The agents already catch errors per task, so a reached budget turns the rest of the work into
"failed: budget reached" results instead of new API calls. The fixes made before that still go on.

Fixers run in parallel, so a run can go over the limit by the calls that were already running
(at most one call per worker).
"""

from __future__ import annotations

import threading
from typing import Any


class BudgetExceeded(Exception):
    pass


class Budget:
    def __init__(self, limit_usd: float | None = None) -> None:
        self.limit_usd = limit_usd  # None = no limit
        self.spent_usd = 0.0
        self._lock = threading.Lock()  # fixers charge from several threads at once

    def check(self) -> None:
        if self.limit_usd is not None and self.spent_usd >= self.limit_usd:
            raise BudgetExceeded(f"budget reached: spent ${self.spent_usd:.4f} of ${self.limit_usd:.2f}")

    def charge(self, model: str, api_usage: Any) -> float:
        """Add the cost of one API response. Returns that cost."""
        from .agent import Usage  # here, to avoid a circular import
        u = Usage()
        u.add(api_usage)
        cost = u.cost(model)
        with self._lock:
            self.spent_usd += cost
        return cost

    @property
    def reached(self) -> bool:
        return self.limit_usd is not None and self.spent_usd >= self.limit_usd


# One budget for the whole process. The pipeline runs every step in the same process,
# so setting the limit once covers them all.
BUDGET = Budget()


def set_limit(limit_usd: float | None) -> None:
    BUDGET.limit_usd = limit_usd
    BUDGET.spent_usd = 0.0
