"""Causal Python strategy port for Perky SMC Ultimate V5 (Perkytradess).

This covers the published script's completed-bar sweep, internal structure,
confluence score, cooldown, and bracket rules. TradingView's drawing layer and
some multi-timeframe inputs are not reproduced; see docs/perky_smc_port.md.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone

from . import market_calendar
from .core import Candle, DataError, finite

SOURCE = "perky_smc_v5"
INTERNAL_LEN = 5
SWING_LEN = 50
SWEEP_LEN = 5
MIN_SCORE = 4
COOLDOWN_BARS = 25
ATR_LEN = 14
OB_ATR_LEN = 200
TP_SL_ATR_MULT = 0.5
STRUCTURE_SL_BUFFER_ATR = 0.25


@dataclass(frozen=True)
class PerkySettings:
    sweep_len: int = SWEEP_LEN
    internal_len: int = INTERNAL_LEN
    swing_len: int = SWING_LEN
    min_score: int = MIN_SCORE
    htf_agreement: int = 0
    cooldown_bars: int = COOLDOWN_BARS
    score_sweep: bool = True
    score_choch: bool = True
    score_fvg: bool = True
    score_ob: bool = True
    score_killzone: bool = True
    score_ema: bool = True
    score_rsi: bool = True
    score_htf: bool = True
    score_volume: bool = True
    gate_all: bool = True
    killzone_only: bool = False
    require_fvg: bool = False
    require_ob: bool = False
    require_choch: bool = False
    require_smc_bias: bool = False
    ema_filter: bool = False
    rsi_filter: bool = False
    stop_mode: str = "Structure"
    stop_atr_mult: float = TP_SL_ATR_MULT
    structure_sl_buffer_atr: float = STRUCTURE_SL_BUFFER_ATR


def settings_from_rules(settings=None):
    """Read Perky inputs from Rules, a plain mapping, or PerkySettings."""
    defaults = PerkySettings()
    if settings is None:
        return defaults
    names = {item.name for item in fields(PerkySettings)}
    if isinstance(settings, PerkySettings):
        config = settings
    else:
        values = {}
        for name in names:
            key = "perky_" + name
            if isinstance(settings, dict):
                if key in settings:
                    values[name] = settings[key]
                elif name in settings:
                    values[name] = settings[name]
            elif hasattr(settings, key):
                values[name] = getattr(settings, key)
            elif hasattr(settings, name):
                values[name] = getattr(settings, name)
        if isinstance(settings, dict):
            unknown = set(settings) - names - {"perky_" + name for name in names}
            if unknown:
                raise DataError("Unknown Perky SMC setting: " + ", ".join(sorted(unknown)))
        config = PerkySettings(**(asdict(defaults) | values))
    bounds = {"sweep_len": (1, 50), "internal_len": (1, 20), "swing_len": (2, 200),
              "min_score": (0, 10), "htf_agreement": (0, 4), "cooldown_bars": (5, 300)}
    for name, (low, high) in bounds.items():
        value = getattr(config, name)
        if type(value) is not int or not low <= value <= high:
            raise DataError(f"Perky {name} must be an integer from {low} to {high}")
    for item in fields(config):
        value = getattr(config, item.name)
        if item.name.startswith("score_") or item.name in {"gate_all", "killzone_only", "require_fvg", "require_ob",
                "require_choch", "require_smc_bias", "ema_filter", "rsi_filter"}:
            if type(value) is not bool:
                raise DataError("Perky " + item.name + " must be true or false")
    if config.stop_mode not in {"Structure", "ATR"}:
        raise DataError("Perky stop mode must be Structure or ATR")
    atr_mult = finite(config.stop_atr_mult, "Perky ATR stop multiplier", 0.1)
    buffer = finite(config.structure_sl_buffer_atr, "Perky structure stop buffer", 0)
    if atr_mult > 5 or buffer > 2:
        raise DataError("Perky stop settings are out of range")
    return config


def _get(bar, name):
    if isinstance(bar, dict):
        return bar.get(name)
    return getattr(bar, name, None)


def _bars(candles):
    result = []
    for raw in candles:
        stamp, interval = _get(raw, "t"), _get(raw, "interval")
        if type(stamp) is not int or type(interval) is not int or interval <= 0:
            raise DataError("Invalid Perky SMC candle timestamp")
        result.append(Candle(stamp, finite(_get(raw, "o"), "open", 0),
                             finite(_get(raw, "h"), "high", 0), finite(_get(raw, "l"), "low", 0),
                             finite(_get(raw, "c"), "close", 0), finite(_get(raw, "v"), "volume", 0), interval))
    if not result:
        raise DataError("Waiting for completed Perky SMC candles")
    interval = result[-1].interval
    previous = None
    for bar in result:
        if bar.interval != interval or bar.t < 0 or bar.t % interval:
            raise DataError("Invalid or mixed Perky SMC candle intervals")
        if bar.h < max(bar.o, bar.c) or bar.l > min(bar.o, bar.c) or bar.l > bar.h:
            raise DataError("Inconsistent Perky SMC OHLC bounds")
        if previous is not None and not market_calendar.follows(previous, bar.t, interval):
            raise DataError("Duplicate, unordered, or missing Perky SMC candles")
        previous = bar.t
    return result


def _rma(values, length):
    out = [None] * len(values)
    valid = []
    value = None
    for i, item in enumerate(values):
        if item is None:
            continue
        valid.append(item)
        if value is None:
            if len(valid) == length:
                value = sum(valid) / length
        else:
            value = (value * (length - 1) + item) / length
        out[i] = value
    return out


def _ema(values, length):
    alpha = 2 / (length + 1)
    out, value = [], None
    for item in values:
        value = item if value is None else alpha * item + (1 - alpha) * value
        out.append(value)
    return out


def _rsi(bars, length=14):
    gains, losses = [None], [None]
    for i in range(1, len(bars)):
        delta = bars[i].c - bars[i - 1].c
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain, avg_loss = _rma(gains, length), _rma(losses, length)
    out = []
    for gain, loss in zip(avg_gain, avg_loss):
        if gain is None or loss is None:
            out.append(None)
        elif loss == 0:
            out.append(100.0 if gain > 0 else 50.0)
        else:
            out.append(100 - 100 / (1 + gain / loss))
    return out


def _atr(bars, length):
    tr = []
    for i, bar in enumerate(bars):
        if i == 0:
            tr.append(bar.h - bar.l)
        else:
            prev = bars[i - 1].c
            tr.append(max(bar.h - bar.l, abs(bar.h - prev), abs(bar.l - prev)))
    return _rma(tr, length)


def _pivot(bars, index, key, length, low):
    if index < length * 2:
        return None
    center = index - length
    value = getattr(bars[center], key)
    for offset in range(1, length + 1):
        older, newer = getattr(bars[center - offset], key), getattr(bars[center + offset], key)
        if (older < value or newer <= value) if low else (older > value or newer >= value):
            return None
    return {"price": value, "bar": center, "bar_ms": bars[center].t}


def _htf_bias_series(bars):
    """Causal approximation of the script's 15m/1h/4h/D EMA20/50 dashboard."""
    interval = bars[-1].interval
    result = [{} for _ in bars]
    for tf in (900_000, 3_600_000, 14_400_000, 86_400_000):
        if tf < interval or tf % interval:
            continue
        groups = {}
        for bar in bars:
            bucket = bar.t // tf
            entry = groups.setdefault(bucket, {"first": bar.t, "last": bar.end, "o": bar.o,
                                                "h": bar.h, "l": bar.l, "c": bar.c, "v": bar.v,
                                                "n": 0})
            entry["last"], entry["h"], entry["l"], entry["c"] = bar.end, max(entry["h"], bar.h), min(entry["l"], bar.l), bar.c
            entry["v"] += bar.v
            entry["n"] += 1
        aggregated = []
        for bucket, row in sorted(groups.items()):
            start, end = bucket * tf, (bucket + 1) * tf - 1
            if row["first"] != start or row["last"] != end or row["n"] * interval != tf:
                continue
            aggregated.append(Candle(start, row["o"], row["h"], row["l"], row["c"], row["v"], tf))
        if not aggregated:
            continue
        fast, slow = _ema([item.c for item in aggregated], 20), _ema([item.c for item in aggregated], 50)
        position = -1
        current_bias = None
        for i, bar in enumerate(bars):
            while position + 1 < len(aggregated) and aggregated[position + 1].end <= bar.end:
                position += 1
                current_bias = 1 if fast[position] > slow[position] else -1 if fast[position] < slow[position] else 0
            if current_bias is not None:
                result[i][tf] = current_bias
    return result


class _PerkyEngine:
    def __init__(self, bars, settings, context_feeds=None):
        self.bars = bars
        self.settings = settings
        self.interval = bars[-1].interval
        self.atr = _atr(bars, ATR_LEN)
        self.atr200 = _atr(bars, OB_ATR_LEN)
        self.parsed_highs, self.parsed_lows = [], []
        for bar, atr in zip(bars, self.atr200):
            if atr is not None and bar.h - bar.l >= 2 * atr:
                self.parsed_highs.append(bar.l)
                self.parsed_lows.append(bar.h)
            else:
                self.parsed_highs.append(bar.h)
                self.parsed_lows.append(bar.l)
        if context_feeds is None:
            # Legacy offline callers without independent context feeds keep the
            # causal approximation; full alignment still requires all four frames.
            self.htf_bias = _htf_bias_series(bars)
        else:
            # Any supplied mapping (including an empty one) is authoritative:
            # missing frames stay missing instead of being fabricated from the
            # chart, and a missing helper is a real dependency error.
            from .pine_mtf import build_bias_series
            self.htf_bias = build_bias_series(bars, context_feeds)
        self.rsi = _rsi(bars)
        closes = [bar.c for bar in bars]
        fast_len, slow_len = ((9, 21) if self.interval < 300_000 else (50, 200))
        self.ema_fast, self.ema_slow = _ema(closes, fast_len), _ema(closes, slow_len)
        self.internal = self._new_structure_state()
        self.swing = self._new_structure_state()
        self.sweep_highs, self.sweep_lows = [], []
        self.swing_points = []
        self.fvgs, self.order_blocks, self.events = [], [], []
        self.last_bull_choch = self.last_bear_choch = False
        self.last_entry = -10**9
        self.last_long_entry = self.last_short_entry = -10**9
        self.cumulative_gap_body = 0.0
        self.latest = None
        self._last_candidates = []
        self._last_fired = []
        self._pre_fvg_long = self._pre_fvg_short = None
        self._pre_ob_long = self._pre_ob_short = None
        self.in_long = False
        self.in_short = False
        self._exit_long = False
        self._exit_short = False
        # Per-bar structural alert flags for the latest completed candle.
        self._bar_alerts = {"internal_bullish_ob": False, "internal_bearish_ob": False,
                            "bullish_fvg": False, "bearish_fvg": False}

    @staticmethod
    def _new_structure_state():
        return {"leg": 0, "high": None, "low": None, "bias": 0}

    def _confirm_structure_pivot(self, index, size, state, internal):
        if index < size:
            return
        candidate = index - size
        highs = [bar.h for bar in self.bars[index - size + 1:index + 1]]
        lows = [bar.l for bar in self.bars[index - size + 1:index + 1]]
        new_leg = 0 if self.bars[candidate].h > max(highs) else 1 if self.bars[candidate].l < min(lows) else state["leg"]
        changed = new_leg != state["leg"]
        if changed:
            state["leg"] = new_leg
            key = "low" if new_leg == 1 else "high"
            state[key] = {"price": getattr(self.bars[candidate], "l" if key == "low" else "h"),
                          "bar": candidate, "bar_ms": self.bars[candidate].t,
                          "known_ms": self.bars[index].end, "known_index": index, "crossed": False}
            if not internal:
                self.swing_points.append({"price": state[key]["price"],
                    "bar_ms": state[key]["bar_ms"], "known_ms": self.bars[index].end,
                    "known_index": index, "side": "long" if key == "high" else "short"})

    def _detect_structure_breaks(self, index, state, internal):
        bar = self.bars[index]
        previous_close = self.bars[index - 1].c if index else bar.c
        found = []
        for key, direction in (("high", 1), ("low", -1)):
            pivot = state[key]
            if pivot is None or pivot["crossed"]:
                continue
            if internal and pivot["price"] == (self.swing[key]["price"] if self.swing[key] else None):
                continue
            broke = (previous_close <= pivot["price"] < bar.c) if direction == 1 else (previous_close >= pivot["price"] > bar.c)
            if not broke:
                continue
            kind = "CHoCH" if state["bias"] == -direction else "BOS"
            pivot["crossed"] = True
            state["bias"] = direction
            event = {"kind": kind, "side": "long" if direction == 1 else "short",
                     "level": pivot["price"], "pivot_ms": pivot["bar_ms"],
                     "time_ms": bar.t, "known_ms": bar.end, "strength": None,
                     "structure": "internal" if internal else "swing"}
            found.append(event)
            if internal:
                self._store_order_block(index, pivot, direction)
        return found

    def _store_order_block(self, index, pivot, direction):
        start = max(0, pivot["bar"])
        indices = range(start, index)
        if start >= index:
            return
        source_index = min(indices, key=lambda i: self.parsed_lows[i]) if direction == 1 else max(indices, key=lambda i: self.parsed_highs[i])
        self.order_blocks.insert(0, {"bias": direction, "low": self.parsed_lows[source_index],
                                     "high": self.parsed_highs[source_index],
                                     "bar_ms": self.bars[source_index].t, "known_ms": self.bars[index].end})
        del self.order_blocks[100:]

    def _update_sweeps(self, index):
        bar = self.bars[index]
        for source, key, low in ((self.sweep_highs, "h", False), (self.sweep_lows, "l", True)):
            point = _pivot(self.bars, index, key, self.settings.sweep_len, low)
            if point:
                point.update(known_ms=bar.end, known_index=index, broken=False, wick_seen=False, mitigated=False)
                source.insert(0, point)
        fired = []
        for point in self.sweep_highs:
            if point["mitigated"]:
                continue
            if not point["broken"]:
                if bar.c > point["price"]:
                    point["mitigated"] = True
                elif not point["wick_seen"] and bar.h > point["price"] and bar.c < point["price"]:
                    point["wick_seen"] = True
                    fired.append({"kind": "SWEEP", "side": "short", "level": point["price"],
                                  "signal_price": bar.h, "pivot_ms": point["bar_ms"]})
        for point in self.sweep_lows:
            if point["mitigated"]:
                continue
            if not point["broken"]:
                if bar.c < point["price"]:
                    point["mitigated"] = True
                elif not point["wick_seen"] and bar.l < point["price"] and bar.c > point["price"]:
                    point["wick_seen"] = True
                    fired.append({"kind": "SWEEP", "side": "long", "level": point["price"],
                                  "signal_price": bar.l, "pivot_ms": point["bar_ms"]})
        self.sweep_highs = [point for point in self.sweep_highs if not point["mitigated"] and index - point["bar"] <= 2000]
        self.sweep_lows = [point for point in self.sweep_lows if not point["mitigated"] and index - point["bar"] <= 2000]
        return fired

    def _delete_invalid_fvgs(self, index):
        bar = self.bars[index]
        self.fvgs = [gap for gap in self.fvgs if not
                     (bar.l < gap["bottom"] if gap["bias"] == 1 else bar.h > gap["top"])]

    def _create_fvgs(self, index):
        bar = self.bars[index]
        if index >= 2:
            previous = self.bars[index - 1]
            delta = (previous.c - previous.o) / (previous.o * 100) if previous.o else 0.0
            self.cumulative_gap_body += abs(delta)
            threshold = self.cumulative_gap_body / index * 2 if index > 0 else 0.0
            if bar.l > self.bars[index - 2].h and previous.c > self.bars[index - 2].h and delta > threshold:
                self._bar_alerts["bullish_fvg"] = True
                self.fvgs.insert(0, {"bias": 1, "top": bar.l, "bottom": self.bars[index - 2].h,
                                     "known_ms": bar.end})
            if bar.h < self.bars[index - 2].l and previous.c < self.bars[index - 2].l and -delta > threshold:
                self._bar_alerts["bearish_fvg"] = True
                self.fvgs.insert(0, {"bias": -1, "top": self.bars[index - 2].l, "bottom": bar.h,
                                     "known_ms": bar.end})
        del self.fvgs[100:]

    def _update_order_blocks(self, index):
        bar = self.bars[index]
        kept = []
        for block in self.order_blocks:
            crossed = bar.h > block["high"] if block["bias"] == -1 else bar.l < block["low"]
            if crossed:
                # Pine alerts "bullish internal OB" when a bullish block is traded through
                # from above, and "bearish internal OB" for the bearish mirror case.
                self._bar_alerts["internal_bullish_ob" if block["bias"] == 1 else "internal_bearish_ob"] = True
            if not crossed:
                kept.append(block)
        self.order_blocks = kept

    def _in_fvg(self, direction, index):
        bar = self.bars[index]
        return any(gap["bias"] == direction and gap["bottom"] <= bar.c <= gap["top"] for gap in self.fvgs)

    def _near_ob(self, direction, index):
        atr = self.atr200[index]
        if atr is None:
            return False
        bar = self.bars[index]
        return any(block["bias"] == direction and
                   (block["low"] <= bar.c <= block["high"] + atr * 2 if direction == 1
                    else block["low"] - atr * 2 <= bar.c <= block["high"])
                   for block in self.order_blocks)

    def _nearest_fvg_target(self, direction, index, atr):
        bar = self.bars[index]
        if direction == 1:
            result = bar.c + atr
            for gap in self.fvgs:
                if gap["bias"] == 1 and gap["bottom"] > bar.c and gap["bottom"] < result:
                    result = gap["bottom"]
            return result
        result = bar.c - atr
        for gap in self.fvgs:
            if gap["bias"] == -1 and gap["top"] < bar.c and gap["top"] > result:
                result = gap["top"]
        return result

    def _nearest_ob_target(self, direction, index, atr):
        bar = self.bars[index]
        if direction == 1:
            result = bar.c + atr * 1.5
            for block in self.order_blocks:
                if block["bias"] == -1 and block["low"] > bar.c and block["low"] < result:
                    result = block["low"]
            return result
        result = bar.c - atr * 1.5
        for block in self.order_blocks:
            if block["bias"] == 1 and block["high"] < bar.c and block["high"] > result:
                result = block["high"]
        return result

    def _update_exit_state(self, index, events):
        """Port Pine's inLong/inShort state machine and its CHoCH/BOS exit flags."""
        bull_bos = any(event.get("kind") == "BOS" and event.get("side") == "long" for event in events)
        bear_bos = any(event.get("kind") == "BOS" and event.get("side") == "short" for event in events)
        bull_choch = any(event.get("kind") == "CHoCH" and event.get("side") == "long"
                         and event.get("structure") == "internal" for event in events)
        bear_choch = any(event.get("kind") == "CHoCH" and event.get("side") == "short"
                         and event.get("structure") == "internal" for event in events)

        fvg_bull = self._in_fvg(1, index) if self.settings.require_fvg else True
        fvg_bear = self._in_fvg(-1, index) if self.settings.require_fvg else True
        ob_bull = self._near_ob(1, index) if self.settings.require_ob else True
        ob_bear = self._near_ob(-1, index) if self.settings.require_ob else True

        # Pine computes the exit booleans from the PREVIOUS inLong/inShort state,
        # before this bar's CHoCH entry flips (Pine 1210-1224). A CHoCH that flips
        # direction therefore still emits the opposite position's exit.
        self._exit_long = self.in_long and (bear_bos or bear_choch)
        self._exit_short = self.in_short and (bull_bos or bull_choch)

        if self.last_bull_choch and not self.in_long and fvg_bull and ob_bull:
            self.in_long, self.in_short = True, False
        if self.last_bear_choch and not self.in_short and fvg_bear and ob_bear:
            self.in_short, self.in_long = True, False
        if self._exit_long:
            self.in_long = False
        if self._exit_short:
            self.in_short = False

    def _score(self, side, sweep, atr200, htf, index):
        bar = self.bars[index]
        direction = 1 if side == "long" else -1
        in_fvg = any(gap["bias"] == direction and gap["bottom"] <= bar.c <= gap["top"] for gap in self.fvgs)
        matching_ob = None
        if atr200 is not None:
            matching_ob = next((block for block in self.order_blocks if block["bias"] == direction and
                                (block["low"] <= bar.c <= block["high"] + atr200 * 2 if direction == 1
                                 else block["low"] - atr200 * 2 <= bar.c <= block["high"])), None)
        near_ob = matching_ob is not None
        minute = datetime.fromtimestamp(bar.t / 1000, timezone.utc).hour * 60 + datetime.fromtimestamp(bar.t / 1000, timezone.utc).minute
        in_kz = 8 * 60 <= minute < 10 * 60 or 13 * 60 + 30 <= minute < 15 * 60 + 30
        fast = self.ema_fast[index]
        above_ema = bar.c > fast
        rsi = self.rsi[index]
        rsi_ok = rsi is not None and (rsi < 70 if direction == 1 else rsi > 30)
        htf_count = sum(value == direction for value in htf.values())
        volume_window = self.bars[max(0, index - 19):index + 1]
        volume_average = sum(item.v for item in volume_window) / 20 if len(volume_window) == 20 else None
        volume_ok = volume_average is not None and bar.v > volume_average
        choch = self.last_bull_choch if direction == 1 else self.last_bear_choch
        features = {"liquidity_sweep": bool(sweep), "choch_confirmed": bool(choch),
                    "fvg_in_direction": bool(in_fvg), "order_block_in_direction": bool(near_ob),
                    "kill_zone": bool(in_kz), "ema_trend": bool(above_ema if direction == 1 else bar.c < fast),
                    "rsi_not_exhausted": bool(rsi_ok), "htf_bias": htf_count >= 2,
                    "volume_above_average": bool(volume_ok)}
        weights = {"liquidity_sweep": (2, self.settings.score_sweep),
                   "choch_confirmed": (1, self.settings.score_choch),
                   "fvg_in_direction": (1, self.settings.score_fvg),
                   "order_block_in_direction": (1, self.settings.score_ob),
                   "kill_zone": (1, self.settings.score_killzone),
                   "ema_trend": (1, self.settings.score_ema),
                   "rsi_not_exhausted": (1, self.settings.score_rsi),
                   "htf_bias": (1, self.settings.score_htf),
                   "volume_above_average": (1, self.settings.score_volume)}
        parts = {name: weight if features[name] and enabled else 0
                 for name, (weight, enabled) in weights.items()}
        order_block = ({"low": matching_ob["low"], "high": matching_ob["high"],
                        "known_ms": matching_ob["known_ms"]} if matching_ob else None)
        return sum(parts.values()), parts, {"count": htf_count, "available": len(htf)}, features, order_block

    def _targets(self, side, atr, index):
        bar = self.bars[index]
        long = side == "long"
        if long:
            # Pine captures FVG/OB targets from pre-update zone arrays with a
            # close±ATR (FVG) and close±1.5ATR (OB) cap; swing remains current.
            t1 = self._pre_fvg_long if self._pre_fvg_long is not None else bar.c + atr
            t2 = self._pre_ob_long if self._pre_ob_long is not None else bar.c + atr * 1.5
            swing = self.swing["high"]["price"] if self.swing["high"] else None
            t3 = swing if swing is not None else bar.c + atr * 2
            return sorted([t1, t2, t3])
        t1 = self._pre_fvg_short if self._pre_fvg_short is not None else bar.c - atr
        t2 = self._pre_ob_short if self._pre_ob_short is not None else bar.c - atr * 1.5
        swing = self.swing["low"]["price"] if self.swing["low"] else None
        t3 = swing if swing is not None else bar.c - atr * 2
        return sorted([t1, t2, t3], reverse=True)

    def _stop(self, side, signal_price, entry_price, atr, index):
        if self.settings.stop_mode == "ATR":
            distance = atr * self.settings.stop_atr_mult
            return entry_price - distance if side == "long" else entry_price + distance
        long = side == "long"
        bar = self.bars[index]
        anchor = min(self.swing["low"]["price"], bar.l) if long and self.swing["low"] else bar.l
        if not long:
            anchor = max(self.swing["high"]["price"], bar.h) if self.swing["high"] else bar.h
        if long:
            structural = min(max(anchor - atr * self.settings.structure_sl_buffer_atr, signal_price - atr * 3), signal_price - atr * 0.15)
            return structural
        structural = max(min(anchor + atr * self.settings.structure_sl_buffer_atr, signal_price + atr * 3), signal_price + atr * 0.15)
        return structural

    def feed(self, index):
        bar = self.bars[index]
        self._bar_alerts = {"internal_bullish_ob": False, "internal_bearish_ob": False,
                            "bullish_fvg": False, "bearish_fvg": False}
        self._last_candidates = []
        self._last_fired = []
        self.latest = None

        # Phase 1 (Pine 922-1012): detect sweeps and capture prior-state inputs
        # before any FVG/OB/structure mutation.
        sweeps = self._update_sweeps(index)
        green_sweep = any(item["side"] == "long" for item in sweeps)
        red_sweep = any(item["side"] == "short" for item in sweeps)

        prior_bias_bull = self.internal["bias"] == 1
        prior_bias_bear = self.internal["bias"] == -1

        ema_long_ok = (not self.settings.ema_filter) or bar.c > self.ema_fast[index]
        ema_short_ok = (not self.settings.ema_filter) or bar.c < self.ema_fast[index]
        rsi = self.rsi[index]
        rsi_long_ok = (not self.settings.rsi_filter) or not (rsi is not None and rsi >= 70)
        rsi_short_ok = (not self.settings.rsi_filter) or not (rsi is not None and rsi <= 30)

        fvg_bull_pre = self._in_fvg(1, index) if self.settings.require_fvg else True
        fvg_bear_pre = self._in_fvg(-1, index) if self.settings.require_fvg else True
        ob_bull_pre = self._near_ob(1, index) if self.settings.require_ob else True
        ob_bear_pre = self._near_ob(-1, index) if self.settings.require_ob else True
        choch_bull_pre = self.last_bull_choch if self.settings.require_choch else True
        choch_bear_pre = self.last_bear_choch if self.settings.require_choch else True
        bias_bull_pre = prior_bias_bull if self.settings.require_smc_bias else True
        bias_bear_pre = prior_bias_bear if self.settings.require_smc_bias else True

        recent = self.bars[max(0, index - 10):index]
        expansion_up = bool(recent and bar.c > max(item.h for item in recent))
        expansion_down = bool(recent and bar.c < min(item.l for item in recent))
        shared_allowed = (index - self.last_entry >= self.settings.cooldown_bars or
                          (index - self.last_entry >= 5 and (expansion_up or expansion_down)))

        sweep_long_raw = green_sweep and bias_bull_pre and choch_bull_pre and fvg_bull_pre and ob_bull_pre and ema_long_ok and rsi_long_ok and shared_allowed
        sweep_short_raw = red_sweep and bias_bear_pre and choch_bear_pre and fvg_bear_pre and ob_bear_pre and ema_short_ok and rsi_short_ok and shared_allowed

        # Pre-update target capture (Pine 524-559): nearest FVG/OB with caps.
        atr = self.atr[index]
        if atr is not None and atr > 0:
            self._pre_fvg_long = self._nearest_fvg_target(1, index, atr)
            self._pre_fvg_short = self._nearest_fvg_target(-1, index, atr)
            self._pre_ob_long = self._nearest_ob_target(1, index, atr)
            self._pre_ob_short = self._nearest_ob_target(-1, index, atr)
        else:
            self._pre_fvg_long = self._pre_fvg_short = None
            self._pre_ob_long = self._pre_ob_short = None

        # Phase 2 (Pine 1148-1170): confirm both pivots, then internal breaks,
        # then swing breaks, so the internal skip compare sees the new swing pivot.
        self._delete_invalid_fvgs(index)
        self._confirm_structure_pivot(index, self.settings.swing_len, self.swing, False)
        self._confirm_structure_pivot(index, self.settings.internal_len, self.internal, True)
        internal_events = self._detect_structure_breaks(index, self.internal, True)
        swing_events = self._detect_structure_breaks(index, self.swing, False)
        events = swing_events + internal_events
        self._update_order_blocks(index)
        self._create_fvgs(index)

        # Persistent CHoCH update (Pine 1198-1203) precedes entry/exit evaluation.
        for event in events:
            self.events.append(event)
            if event["structure"] == "internal" and event["kind"] == "CHoCH":
                self.last_bull_choch = event["side"] == "long"
                self.last_bear_choch = event["side"] == "short"

        # Phase 3 (Pine 1210-1224): exits from old state, then entry flips.
        self._update_exit_state(index, events)

        if atr is None or atr <= 0:
            self.latest = None
            return

        htf = self.htf_bias[index]

        # Post-update score and quality (Pine 1267-1275).
        score_long, parts_long, htf_long, features_long, ob_long = self._score("long", green_sweep, self.atr200[index], htf, index)
        score_short, parts_short, htf_short, features_short, ob_short = self._score("short", red_sweep, self.atr200[index], htf, index)
        qual_long = (score_long >= self.settings.min_score and htf_long["count"] >= self.settings.htf_agreement
                     and (not self.settings.killzone_only or features_long["kill_zone"]))
        qual_short = (score_short >= self.settings.min_score and htf_short["count"] >= self.settings.htf_agreement
                      and (not self.settings.killzone_only or features_short["kill_zone"]))

        # Post-update FVG/OB conf for CHoCH's extra gate (Pine 1205-1208).
        fvg_bull_post = self._in_fvg(1, index) if self.settings.require_fvg else True
        fvg_bear_post = self._in_fvg(-1, index) if self.settings.require_fvg else True
        ob_bull_post = self._near_ob(1, index) if self.settings.require_ob else True
        ob_bear_post = self._near_ob(-1, index) if self.settings.require_ob else True

        # Directional cooldown and extra gates (Pine 1278-1282).
        long_cd = (index - self.last_long_entry >= self.settings.cooldown_bars or
                   (index - self.last_long_entry >= 5 and (expansion_up or expansion_down)))
        short_cd = (index - self.last_short_entry >= self.settings.cooldown_bars or
                    (index - self.last_short_entry >= 5 and (expansion_up or expansion_down)))
        extra_long = (not self.settings.gate_all) or (long_cd and fvg_bull_post and ob_bull_post and ema_long_ok and rsi_long_ok)
        extra_short = (not self.settings.gate_all) or (short_cd and fvg_bear_post and ob_bear_post and ema_short_ok and rsi_short_ok)

        bull_choch = any(event.get("kind") == "CHoCH" and event.get("side") == "long"
                         and event.get("structure") == "internal" for event in internal_events)
        bear_choch = any(event.get("kind") == "CHoCH" and event.get("side") == "short"
                         and event.get("structure") == "internal" for event in internal_events)

        # Momentum signals always honor EMA/RSI (Pine 252-255); no FVG/OB/bias.
        if index >= 2:
            bull_momentum = bar.c > bar.o and self.bars[index - 1].c < self.bars[index - 1].o and self.bars[index - 2].c < self.bars[index - 2].o
            bear_momentum = bar.c < bar.o and self.bars[index - 1].c > self.bars[index - 1].o and self.bars[index - 2].c > self.bars[index - 2].o
        else:
            bull_momentum = bear_momentum = False
        mom_call_signal = bull_momentum and ema_long_ok and rsi_long_ok
        mom_put_signal = bear_momentum and ema_short_ok and rsi_short_ok

        # Firing booleans (Pine 1285-1289).
        sweep_long_fire = sweep_long_raw and qual_long
        sweep_short_fire = sweep_short_raw and qual_short
        choch_long_fire = bull_choch and not sweep_long_fire and qual_long and extra_long
        choch_short_fire = bear_choch and not sweep_short_fire and qual_short and extra_short
        mom_call_fire = mom_call_signal and not sweep_long_fire and not bull_choch and (not self.settings.gate_all or (long_cd and qual_long))
        mom_put_fire = mom_put_signal and not sweep_short_fire and not bear_choch and (not self.settings.gate_all or (short_cd and qual_short))

        side_specs = {
            "long": {"sweep_present": green_sweep, "sweep_fire": sweep_long_fire,
                     "choch_present": bull_choch, "choch_fire": choch_long_fire,
                     "mom_present": mom_call_signal, "mom_fire": mom_call_fire,
                     "score": score_long, "parts": parts_long, "htf": htf_long,
                     "features": features_long, "order_block": ob_long, "side_cd": long_cd},
            "short": {"sweep_present": red_sweep, "sweep_fire": sweep_short_fire,
                      "choch_present": bear_choch, "choch_fire": choch_short_fire,
                      "mom_present": mom_put_signal, "mom_fire": mom_put_fire,
                      "score": score_short, "parts": parts_short, "htf": htf_short,
                      "features": features_short, "order_block": ob_short, "side_cd": short_cd},
        }

        fired = []
        had_candidate = False
        for side in ("long", "short"):
            spec = side_specs[side]
            # Select the engine that actually fired first; a raw sweep that did
            # not qualify must not shadow a valid CHoCH or momentum (Pine 1285-1289).
            if spec["sweep_fire"]:
                kind, qualifies, cooldown_allowed = "SWEEP", True, shared_allowed
            elif spec["choch_fire"]:
                kind, qualifies, cooldown_allowed = "CHoCH", True, spec["side_cd"]
            elif spec["mom_fire"]:
                kind, qualifies, cooldown_allowed = "MOMENTUM", True, spec["side_cd"]
            elif spec["sweep_present"]:
                kind, qualifies, cooldown_allowed = "SWEEP", False, shared_allowed
            elif spec["choch_present"]:
                kind, qualifies, cooldown_allowed = "CHoCH", False, spec["side_cd"]
            elif spec["mom_present"]:
                kind, qualifies, cooldown_allowed = "MOMENTUM", False, spec["side_cd"]
            else:
                continue
            had_candidate = True
            long = side == "long"
            if kind == "SWEEP":
                sweep_item = next(item for item in sweeps if item["side"] == side)
                level = sweep_item.get("level")
                signal_price = sweep_item["signal_price"]
            elif kind == "CHoCH":
                level = None
                signal_price = bar.l if long else bar.h
            else:
                level = None
                signal_price = bar.l if long else bar.h
            signal = {"kind": kind, "side": side, "level": level,
                      "signal_price": signal_price, "signal_ms": bar.t, "signal_end": bar.end,
                      "known_ms": bar.end, "score": spec["score"], "minimum_score": self.settings.min_score,
                      "score_parts": spec["parts"], "htf_agreement": spec["htf"],
                      "score_features": spec["features"], "order_block": spec["order_block"],
                      "qualifies": bool(qualifies), "atr": atr, "cooldown_allowed": bool(cooldown_allowed),
                      "bullish_bias": self.internal["bias"] == 1, "bearish_bias": self.internal["bias"] == -1}
            if qualifies and kind in {"SWEEP", "CHoCH"}:
                signal["targets"] = self._targets(side, atr, index)
                signal["stop"] = self._stop(side, signal_price, signal_price, atr, index)
            self._last_candidates.append(signal)
            self.latest = signal
            if qualifies:
                if kind in {"SWEEP", "CHoCH"}:
                    # Sweep/CHoCH update shared+directional timestamps.
                    self.last_entry = index
                    if side == "long":
                        self.last_long_entry = index
                    else:
                        self.last_short_entry = index
                elif self.settings.gate_all:
                    # Momentum updates only the shared timestamp, and only with
                    # the Filtered-mode gate enabled (Pine 1317-1334).
                    self.last_entry = index
                fired.append(signal)
        if not had_candidate:
            self.latest = None

        for event in sweeps:
            self.events.append({**event, "known_ms": bar.end, "time_ms": bar.t, "strength": None,
                                "structure": "sweep"})
        for signal in fired:
            if signal["kind"] == "MOMENTUM":
                self.events.append({"kind": "MOMENTUM", "side": signal["side"], "level": None,
                                    "signal_price": signal["signal_price"], "signal_ms": bar.t,
                                    "time_ms": bar.t, "known_ms": bar.end, "strength": None,
                                    "structure": "momentum"})
        self._last_fired = fired

    def _alert_flags(self):
        """Mirror the published Pine alert conditions for the latest completed candle."""
        last_end = self.bars[-1].end
        bar_events = [event for event in self.events if event.get("known_ms") == last_end]

        def has(kind, structure, side):
            return any(event.get("kind") == kind and event.get("structure") == structure
                       and event.get("side") == side for event in bar_events)

        flags = {
            "Internal Bullish BOS": has("BOS", "internal", "long"),
            "Internal Bullish CHoCH": has("CHoCH", "internal", "long"),
            "Internal Bearish BOS": has("BOS", "internal", "short"),
            "Internal Bearish CHoCH": has("CHoCH", "internal", "short"),
            "Bullish BOS": has("BOS", "swing", "long"),
            "Bullish CHoCH": has("CHoCH", "swing", "long"),
            "Bearish BOS": has("BOS", "swing", "short"),
            "Bearish CHoCH": has("CHoCH", "swing", "short"),
            "Bullish Internal OB Breakout": self._bar_alerts["internal_bullish_ob"],
            "Bearish Internal OB Breakout": self._bar_alerts["internal_bearish_ob"],
            "Bullish FVG": self._bar_alerts["bullish_fvg"],
            "Bearish FVG": self._bar_alerts["bearish_fvg"],
            "Exit Long": self._exit_long,
            "Exit Short": self._exit_short,
        }
        fired = self._last_fired
        for title, kind, side in (("▲ CALL Entry — Sweep", "SWEEP", "long"),
                                   ("▼ PUT Entry — Sweep", "SWEEP", "short"),
                                   ("▲ CALL Entry — CHoCH", "CHoCH", "long"),
                                   ("▼ PUT Entry — CHoCH", "CHoCH", "short"),
                                   ("▲ Momentum CALL", "MOMENTUM", "long"),
                                   ("▼ Momentum PUT", "MOMENTUM", "short")):
            flags[title] = any(signal.get("kind") == kind and signal.get("side") == side for signal in fired)

        if len(self.bars) >= 2:
            previous_fast, previous_slow = self.ema_fast[-2], self.ema_slow[-2]
            fast, slow = self.ema_fast[-1], self.ema_slow[-1]
            flags["✦ Golden Cross"] = fast > slow and previous_fast <= previous_slow
            flags["✦ Death Cross"] = fast < slow and previous_fast >= previous_slow
        else:
            flags["✦ Golden Cross"] = flags["✦ Death Cross"] = False

        if len(self.bars) >= 2 and self.rsi[-1] is not None and self.rsi[-2] is not None:
            flags["RSI Overbought"] = self.rsi[-1] >= 70 and self.rsi[-2] < 70
            flags["RSI Oversold"] = self.rsi[-1] <= 30 and self.rsi[-2] > 30
        else:
            flags["RSI Overbought"] = flags["RSI Oversold"] = False

        # Pine's full alignment requires all four dashboard timeframes; a partial
        # derivation (for example 1H input cannot produce 15m) is never "full".
        biases = list(self.htf_bias[-1].values())
        flags["✦ Full Bullish Alignment"] = len(biases) == 4 and all(value == 1 for value in biases)
        flags["✦ Full Bearish Alignment"] = len(biases) == 4 and all(value == -1 for value in biases)
        return flags

    def snapshot(self):
        last = self.bars[-1]
        settings = asdict(self.settings) | {"mode": "Filtered"}
        strategy = {"source": SOURCE, "script_title": "Perky SMC Ultimate V5", "status": "ready",
                    "asof_ms": last.end, "interval_ms": self.interval, "last_bar_ms": last.t,
                    "last_closed_ms": last.end, "close": last.c,
                    "regime": {1: "bullish", -1: "bearish", 0: "neutral"}[self.internal["bias"]],
                    "internal_bias": self.internal["bias"],
                    "swing_high": self.swing["high"]["price"] if self.swing["high"] else None,
                    "swing_low": self.swing["low"]["price"] if self.swing["low"] else None,
                    "events": [dict(event) for event in self.events],
                    "signal": copy_signal(self.latest),
                    "signals": [copy_signal(item) for item in getattr(self, "_last_candidates", [])],
                    "qualified_signals": [copy_signal(item) for item in getattr(self, "_last_fired", [])],
                    "settings": settings}
        liquidity = []
        for point in self.swing_points:
            later = next((bar for bar in self.bars[point["known_index"]+1:]
                          if (bar.h >= point["price"] if point["side"] == "long" else bar.l <= point["price"])), None)
            liquidity.append({k: point[k] for k in ("side", "price", "bar_ms", "known_ms")} |
                             {"taken": later is not None, "taken_ms": later.end if later else None})
        zones = [{"id": f"ob:{block['known_ms']}:{block['bias']}",
                  "kind": "OB", "side": "long" if block["bias"] == 1 else "short",
                  "low": block["low"], "high": block["high"], "created_ms": block["bar_ms"],
                  "known_ms": block["known_ms"], "status": "active", "score": 1, "touches": 0}
                 for block in self.order_blocks]
        zones.extend({"id": f"fvg:{gap['known_ms']}:{gap['bias']}", "kind": "FVG",
                      "side": "long" if gap["bias"] == 1 else "short", "low": gap["bottom"],
                      "high": gap["top"], "created_ms": gap["known_ms"],
                      "known_ms": gap["known_ms"], "status": "active", "score": 1, "touches": 0}
                     for gap in self.fvgs)
        current_signal = self.latest
        quality = {"source": SOURCE, "score": current_signal.get("score") if current_signal else None,
                   "score_parts": dict(current_signal.get("score_parts", {})) if current_signal else {},
                   "minimum_score": self.settings.min_score, "mode": "Filtered",
                   "note": "Perky SMC confluence score, not a probability of profit."}
        return {**strategy, "source": "pine_smc", "perky": strategy,
                "liquidity": liquidity, "zones": zones,
                "alerts": self._alert_flags(),
                "unported_alerts": ["Equal Highs", "Equal Lows", "Bullish Swing OB Breakout",
                                    "Bearish Swing OB Breakout"],
                "quality": quality, "structure_quality": quality}


def copy_signal(signal):
    if signal is None:
        return None
    return {key: (dict(value) if isinstance(value, dict) else list(value) if isinstance(value, list) else value)
            for key, value in signal.items()}


def run_perky_strategy(candles, now=None, settings=None, context_feeds=None):
    bars = _bars(candles)
    if now is not None:
        if type(now) is not int or now < 0:
            raise DataError("Invalid Perky SMC observation time")
        bars = [bar for bar in bars if bar.end < now]
        if not bars:
            raise DataError("Waiting for a completed Perky SMC candle")
    engine = _PerkyEngine(bars, settings_from_rules(settings), context_feeds=context_feeds)
    for index in range(len(bars)):
        engine.feed(index)
    return engine.snapshot()


__all__ = ["PerkySettings", "run_perky_strategy", "settings_from_rules"]
