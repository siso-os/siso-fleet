"""GitHub's limits by the minute, kept here so that nobody runs into them. Meeting one stops every agent, and meeting it often gets an account banned.

Reads may use half of each minute's points: a read storm then never holds up a merge, and the calls this hub does not see (other machines,
`git`'s own helpers, a browser) have room. GitHub does not say whether a 304 costs a point, so it is counted.
https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api#about-secondary-rate-limits
"""
from __future__ import annotations

import threading
import time
from collections import deque

POINTS = {"rest": 900, "graphql": 2000}      # a minute; a read costs 1, a write 5
WRITES = ((60, 80), (3600, 500))             # (seconds, how many)
PATIENCE = 60                                # a call waits this long for room, then its caller is told when to come back


class Pace:
    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep, self.lock = clock, sleep, threading.Lock()
        self.spent = {name: deque() for name in (*POINTS, "writes")}

    def _until(self, name: str, span: float, most: int, points: int) -> float:
        """Seconds until `points` more fit into the last `span` seconds."""
        now = self.clock()
        inside = [(at, cost) for at, cost in self.spent[name] if at > now - span]
        over, wait = sum(cost for _, cost in inside) + points - most, 0.0
        for at, cost in inside:
            if over <= 0:
                break
            over, wait = over - cost, at + span - now
        return wait

    def enter(self, api: str, write: bool = False) -> float:
        """Takes a place, after a wait if need be. Returns 0, or the seconds to come back in when that is too long to wait here."""
        points, most = (5, POINTS[api]) if write else (1, POINTS[api] // 2)
        rules = [(api, 60, most, points), *(("writes", span, many, 1) for span, many in WRITES if write)]
        deadline = self.clock() + PATIENCE
        while True:
            with self.lock:
                wait = max(self._until(*rule) for rule in rules)
                if wait <= 0:
                    for name, cost in ((api, points), *((("writes", 1),) if write else ())):
                        self.spent[name].append((self.clock(), cost))
                        while self.spent[name][0][0] <= self.clock() - (3600 if name == "writes" else 60):
                            self.spent[name].popleft()
                    return 0.0
            if self.clock() + wait > deadline:
                return wait
            self.sleep(wait)

    def status(self) -> dict:
        with self.lock:
            now = self.clock()
            last = {name: sum(cost for at, cost in rows if at > now - 60) for name, rows in self.spent.items()}
        return {name: {"last_minute": last[name], "limit": POINTS.get(name, WRITES[0][1])} for name in last}
