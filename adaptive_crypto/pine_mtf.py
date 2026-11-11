"""Causal multi-timeframe EMA-bias context matching the Pine dashboard.

This helper reproduces the four-timeframe EMA20/EMA50 bias (``f_bias``) used
by ``scripts/pine/perky_smc_ultimate_v5.pine`` for its 15m/1h/4h/D dashboard.
Unlike ``perky_smc._htf_bias_series``, which aggregates higher frames from the
chart's own bars, this module consumes independent per-timeframe candle feeds.
That lets a 1h chart observe a native 15m bias that its own bars cannot
express, and it avoids forwarding the chart's EMA state onto a higher frame.

Bias is ``+1`` when EMA20 is above EMA50, ``-1`` when below, and ``0`` when
equal. Every frame is evaluated causally against completed bars only: at a
chart bar the most recent eligible context candle must close at the latest
completed UTC boundary for its timeframe, otherwise that frame is omitted for
that bar rather than forward-filled. History coverage (EMA warm-up) is a real
limitation and is not padded or fabricated.

The caller is responsible for passing the correct market feeds; ``feeds`` maps
an interval to a list of :class:`~adaptive_crypto.core.Candle` with no symbol
metadata attached.
"""
from __future__ import annotations

import math

from adaptive_crypto import market_calendar
from adaptive_crypto.core import Candle


DASHBOARD_INTERVALS = (900_000, 3_600_000, 14_400_000, 86_400_000)

_FAST = 20
_SLOW = 50


def _bias(fast, slow):
    return 1 if fast > slow else -1 if fast < slow else 0


def _valid_candle(candle, interval):
    if candle.interval != interval:
        return False
    t = candle.t
    if type(t) is not int or t < 0 or t % interval:
        return False
    try:
        o, h, l, c, v = (float(x) for x in (candle.o, candle.h, candle.l, candle.c, candle.v))
    except (TypeError, ValueError, OverflowError):
        return False
    if not all(math.isfinite(x) for x in (o, h, l, c, v)):
        return False
    if v < 0.0 or h < max(o, c, l) or l > min(o, c, l):
        return False
    return True


def _candle_end(candle):
    """Return a candle's end, or None when its timestamp/interval is malformed."""
    if type(candle.t) is not int or type(candle.interval) is not int:
        return None
    return candle.t + candle.interval - 1


def _valid_prefix(feed, interval, last_chart_end):
    """Longest valid contiguous prefix, ignoring bars past the chart window."""
    valid = []
    prev_t = None
    for candle in feed:
        end = _candle_end(candle)
        if end is None:
            break
        if end > last_chart_end:
            break
        if not _valid_candle(candle, interval):
            break
        if prev_t is not None and not market_calendar.follows(prev_t, candle.t, interval):
            break
        valid.append(candle)
        prev_t = candle.t
    return valid


def _bias_series(closes, restart_flags):
    fast = []
    slow = []
    fast_value = None
    slow_value = None
    alpha_fast = 2.0 / (_FAST + 1)
    alpha_slow = 2.0 / (_SLOW + 1)
    for item, restart in zip(closes, restart_flags):
        if fast_value is None or restart:
            fast_value = float(item)
        else:
            fast_value = alpha_fast * item + (1.0 - alpha_fast) * fast_value
        if slow_value is None or restart:
            slow_value = float(item)
        else:
            slow_value = alpha_slow * item + (1.0 - alpha_slow) * slow_value
        fast.append(fast_value)
        slow.append(slow_value)
    return [_bias(f, s) for f, s in zip(fast, slow)]


def _derive_daily(h4_feed, last_chart_end):
    """Build complete UTC days from a valid H4 prefix.

    A daily candle is exactly six consecutive H4 bars starting at 00:00 UTC and
    ending at 23:59:59.999. Partial day groups are discarded and never bridged.
    Returns ``(candles, day_numbers)`` where ``day_numbers`` encodes contiguous
    UTC day indices so EMA warm-up can reset across missing days.
    """
    valid = _valid_prefix(h4_feed, 14_400_000, last_chart_end)
    groups = {}
    for candle in valid:
        day_start = (candle.t // 86_400_000) * 86_400_000
        groups.setdefault(day_start, []).append(candle)
    daily = []
    day_numbers = []
    for day_start in sorted(groups):
        bars = groups[day_start]
        if len(bars) != 6 or bars[0].t != day_start:
            continue
        candle = Candle(
            day_start,
            bars[0].o,
            max(b.h for b in bars),
            min(b.l for b in bars),
            bars[-1].c,
            sum(b.v for b in bars),
            86_400_000,
        )
        daily.append(candle)
        day_numbers.append(day_start // 86_400_000)
    return daily, day_numbers


def build_bias_series(chart_bars, feeds):
    """Return a 1:1 list of per-bar bias dicts keyed only by dashboard frame.

    Each entry maps an interval from :data:`DASHBOARD_INTERVALS` to ``+1``,
    ``-1``, or ``0``. Frames missing from ``feeds`` are omitted; the daily
    frame is derived from H4 when not supplied explicitly. An empty
    ``chart_bars`` input yields ``[]``. Inputs are never mutated.
    """
    if not chart_bars:
        return []
    last_chart_end = chart_bars[-1].end
    frames = {}
    for tf in DASHBOARD_INTERVALS:
        if tf == 86_400_000 and tf not in feeds:
            h4 = feeds.get(14_400_000)
            if h4 is None:
                continue
            daily, day_numbers = _derive_daily(h4, last_chart_end)
            if not daily:
                continue
            restart = [False] + [
                day_numbers[i] != day_numbers[i - 1] + 1 for i in range(1, len(day_numbers))
            ]
            biases = _bias_series([c.c for c in daily], restart)
            frames[tf] = (daily, biases)
            continue
        feed = feeds.get(tf)
        if feed is None:
            continue
        valid = _valid_prefix(feed, tf, last_chart_end)
        if not valid:
            continue
        biases = _bias_series([c.c for c in valid], [False] * len(valid))
        frames[tf] = (valid, biases)

    result = [{} for _ in chart_bars]
    positions = {tf: 0 for tf in frames}
    for i, bar in enumerate(chart_bars):
        end = bar.end
        for tf, (candles, biases) in frames.items():
            pos = positions[tf]
            while pos < len(candles) and candles[pos].end <= end:
                pos += 1
            positions[tf] = pos
            if pos == 0:
                continue
            j = pos - 1
            boundary = (end + 1) // tf * tf - 1
            if candles[j].end == boundary or (market_calendar.sessioned() and candles[j].end >= end - tf):
                result[i][tf] = biases[j]
    return result
