"""Per-stage timing for one takeover run. Holds stage names, counts and durations only, never content."""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Callable, Dict, Iterator, List


class StageTimer:
    def __init__(self, clock: Callable[[], float] = time.perf_counter):
        self._clock = clock
        self._started = clock()
        self._nested: List[float] = []   # for each open stage: time spent in stages nested inside it
        self.totals: Dict[str, float] = {}
        self.counts: Dict[str, int] = {}

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        """Add the body's time to ``name``, minus any nested stage, which is counted under its own name."""
        self._nested.append(0.0)
        began = self._clock()
        try:
            yield
        finally:
            elapsed = self._clock() - began
            self.totals[name] = self.totals.get(name, 0.0) + elapsed - self._nested.pop()
            self.counts[name] = self.counts.get(name, 0) + 1
            if self._nested:
                self._nested[-1] += elapsed

    def summary(self) -> str:
        """``total=4210ms decide=3000ms/2 act=600ms/2``: total since construction, stages slowest first."""
        parts = [f"total={(self._clock() - self._started) * 1000:.0f}ms"]
        for name, seconds in sorted(self.totals.items(), key=lambda kv: kv[1], reverse=True):
            parts.append(f"{name}={seconds * 1000:.0f}ms/{self.counts[name]}")
        return " ".join(parts)
