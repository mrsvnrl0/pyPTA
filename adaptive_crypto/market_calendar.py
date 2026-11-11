"""Completed-candle clocks for continuous and session-based markets.

Cryptocurrency venues trade continuously, so the newest completed candle
always ends at the previous UTC interval boundary and history has no gaps.
FOREX and stock markets close; their newest completed candle is whatever the
data vendor last published, and gaps between sessions are legitimate.

Every completed-candle gate asks the *active* clock, which defaults to the
continuous one. Only code that handles a session-based asset activates a
different clock, so a missed call site fails closed (reports stale data).
"""
from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager


class ContinuousClock:
    """A market that never closes: plain UTC interval arithmetic."""
    sessioned = False

    def latest_close(self, now, interval):
        return now // interval * interval - 1

    def follows(self, previous, start, interval):
        return start == previous + interval


class SessionClock:
    """Vendor-observed sessions for one instrument.

    The provider records the end of the newest completed candle it received
    for each interval. That observation only counts while the wall clock is
    still inside the interval bucket in which it was made; afterwards a new
    candle may exist, so the clock falls back to UTC arithmetic and the feed
    reads as stale until the provider observes again.
    """
    sessioned = True

    def __init__(self):
        self._lock = threading.Lock()
        self._observed = {}

    def record(self, interval, last_end, observed_ms):
        with self._lock:
            self._observed[interval] = (last_end, observed_ms)

    def clear(self):
        with self._lock:
            self._observed.clear()

    def latest_close(self, now, interval):
        grid = now // interval * interval - 1
        with self._lock:
            seen = self._observed.get(interval)
        if seen is None:
            return grid
        last_end, observed = seen
        if observed > now or observed // interval != now // interval or not last_end <= grid:
            return grid
        return last_end

    def follows(self, previous, start, interval):
        return start > previous and start % interval == 0


CONTINUOUS = ContinuousClock()
_ACTIVE = contextvars.ContextVar("pypta_market_clock", default=CONTINUOUS)


def active():
    return _ACTIVE.get()


@contextmanager
def use_clock(clock):
    token = _ACTIVE.set(clock if clock is not None else CONTINUOUS)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def latest_close(now, interval):
    """End (ms) of the newest candle that should be complete at ``now``."""
    return _ACTIVE.get().latest_close(now, interval)


def latest_start(now, interval):
    return latest_close(now, interval) - interval + 1


def follows(previous, start, interval):
    """Whether ``start`` is a legal successor of the candle starting at ``previous``."""
    return _ACTIVE.get().follows(previous, start, interval)


def sessioned():
    return _ACTIVE.get().sessioned


__all__ = ["CONTINUOUS", "ContinuousClock", "SessionClock", "active", "follows",
           "latest_close", "latest_start", "sessioned", "use_clock"]
