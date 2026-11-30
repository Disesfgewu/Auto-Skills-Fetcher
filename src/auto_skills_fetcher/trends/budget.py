"""Rate budget for trend-radar HTTP calls.

Every adapter call goes through ``Budget.spend(kind)``. Kinds: ``core``, ``search``,
``code_search``, ``graphql``, ``external``. When a kind runs dry the adapter stops and
returns what it already has. Optional per-minute refill (for GitHub search) may sleep,
but the total sleep over the Budget's lifetime never exceeds ``max_total_sleep`` (60s).
"""

from __future__ import annotations

import json
import time
from typing import Callable

KINDS = ("core", "search", "code_search", "graphql", "external")

# GitHub documented limits per window (search: per minute; core/graphql: per hour).
SEARCH_PER_MINUTE = 30
CODE_SEARCH_PER_MINUTE = 10
DEFAULT_EXTERNAL = 200
RATE_LIMIT_URL = "https://api.github.com/rate_limit"

HttpGet = Callable[[str, dict], tuple]


class Budget:
    def __init__(
        self,
        limits: dict[str, int],
        *,
        refill: dict[str, tuple[int, float]] | None = None,
        max_total_sleep: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._remaining = {k: max(0, int(v)) for k, v in limits.items()}
        self._refill = dict(refill or {})
        self._max_total_sleep = max(0.0, min(60.0, float(max_total_sleep)))
        self._clock = clock
        self._sleep = sleep
        self._slept = 0.0
        start = clock()
        self._window_start = {k: start for k in self._refill}
        self.spent: dict[str, int] = {}

    def remaining(self, kind: str) -> int:
        return self._remaining.get(kind, 0)

    def spend(self, kind: str) -> bool:
        if self._remaining.get(kind, 0) > 0:
            self._remaining[kind] -= 1
            self.spent[kind] = self.spent.get(kind, 0) + 1
            return True
        if kind not in self._refill:
            return False
        amount, period = self._refill[kind]
        wait = max(0.0, period - (self._clock() - self._window_start[kind]))
        if self._slept + wait > self._max_total_sleep:
            return False
        if wait > 0:
            self._sleep(wait)
            self._slept += wait
        self._window_start[kind] = self._clock()
        self._remaining[kind] = max(0, int(amount))
        return self.spend(kind) if self._remaining[kind] > 0 else False

    @classmethod
    def from_github(cls, http_get: HttpGet, token: str | None, **kwargs) -> "Budget":
        """Build a Budget from ``/rate_limit`` (that endpoint is free and not counted)."""
        if token:
            limits = {"core": 1000, "search": 10, "code_search": 5, "graphql": 1000}
        else:
            limits = {"core": 60, "search": 10, "code_search": 0, "graphql": 0}
        try:
            status, _, body = http_get(RATE_LIMIT_URL, {"Accept": "application/vnd.github+json"})
            if status == 200:
                resources = json.loads(body.decode("utf-8")).get("resources", {})
                for kind in ("core", "search", "code_search", "graphql"):
                    res = resources.get(kind)
                    if isinstance(res, dict) and "remaining" in res:
                        limits[kind] = int(res["remaining"])
        except Exception:  # noqa: BLE001 - fall back to conservative defaults
            pass
        limits["external"] = DEFAULT_EXTERNAL
        refill = {}
        if token:
            refill = {"search": (SEARCH_PER_MINUTE, 60.0), "code_search": (CODE_SEARCH_PER_MINUTE, 60.0)}
        kwargs.setdefault("refill", refill)
        return cls(limits, **kwargs)
