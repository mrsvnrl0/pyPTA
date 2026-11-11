"""FOREX and stock candles for the Perky SMC strategy (Yahoo Finance chart data).

This feed never serves the Parente network. Candles are completed-only and
sit on the UTC interval grid like the cryptocurrency feeds, but sessions
close: gaps between sessions are legitimate and the newest completed candle
is the newest one the vendor has published. Each instrument therefore owns a
``SessionClock`` that the completed-candle gates consult.

Vendor limits that shape this module:
* intraday history is bounded (about 60 days below one hour), so hourly and
  4H stock candles are aggregated from 30-minute bars on the UTC grid;
* the last row of a response is the still-forming bar and is dropped;
* there is no order book: the quote is the last traded/indicative price and
  is declared non-executable; spot FOREX reports zero volume.
"""
from __future__ import annotations

import threading
import time

import requests

from .asset_class import FOREX, STOCK
from .core import Candle, DataError, H4, finite, normalise_pair
from .market_calendar import SessionClock

M1, M5, M15, M30, H1 = 60_000, 300_000, 900_000, 1_800_000, 3_600_000
# Served interval -> (vendor interval, vendor range, base interval in ms).
PLANS = {
    M1: ("1m", "5d", M1),
    M5: ("5m", "1mo", M5),
    M15: ("15m", "60d", M15),
    M30: ("30m", "60d", M30),
    H1: ("30m", "60d", M30),
    H4: ("30m", "60d", M30),
}
FOREX_HOURLY = {H1: ("60m", "6mo", H1), H4: ("60m", "2y", H1)}
MAX_BARS = 600
MIN_BARS = 30
STOCK_TYPES = {"EQUITY", "ETF"}
SUGGESTED = {
    FOREX: ["EUR/USD", "GBP/USD", "AUD/USD", "NZD/USD", "USD/JPY", "USD/CHF", "USD/CAD",
            "EUR/GBP", "EUR/JPY", "GBP/JPY", "EUR/CHF", "AUD/JPY"],
    STOCK: ["AAPL/USD", "MSFT/USD", "NVDA/USD", "AMZN/USD", "GOOGL/USD", "META/USD",
            "TSLA/USD", "JPM/USD", "SPY/USD", "QQQ/USD"],
}


def vendor_symbol(pair, asset_class):
    pair = normalise_pair(pair)
    base, quote = pair.split("/")
    if asset_class == FOREX:
        if not (len(base) == 3 and len(quote) == 3 and base.isalpha() and quote.isalpha()):
            raise DataError(pair + ": a FOREX pair needs two three-letter currencies, such as EUR/USD")
        return base + quote + "=X"
    if asset_class == STOCK:
        if not quote.isalpha() or len(quote) != 3:
            raise DataError(pair + ": write a stock as TICKER/CURRENCY, such as AAPL/USD")
        return base
    raise DataError("This data source serves FOREX and stocks only")


def aggregate(bars, interval):
    """Group completed base bars into UTC-grid candles; partial session buckets are real bars."""
    if not bars or bars[0].interval == interval:
        return list(bars)
    result = []
    for bar in bars:
        start = bar.t // interval * interval
        if result and result[-1].t == start:
            last = result[-1]
            result[-1] = Candle(start, last.o, max(last.h, bar.h), min(last.l, bar.l), bar.c, last.v + bar.v, interval)
        else:
            result.append(Candle(start, bar.o, bar.h, bar.l, bar.c, bar.v, interval))
    return result


def parse_chart(body, symbol, base_interval, now, traded_volume=False):
    """Return (meta, completed base bars) from one chart response, dropping unusable rows.

    ``traded_volume`` marks instruments that report real volume (stocks). After
    a session the vendor appends a flat zero-volume row stamped at the close; it
    is not a candle and disappears the next day, so it is never served.
    """
    try:
        chart = body["chart"]
        if chart.get("error") or not chart.get("result"):
            raise DataError("no data")
        result = chart["result"][0]
        meta = result["meta"]
        # The vendor names USD-base pairs by their quote alone (USDJPY=X is JPY=X).
        if meta.get("symbol") not in {symbol, symbol[3:] if symbol.startswith("USD") and symbol.endswith("=X") else symbol}:
            raise DataError("symbol mismatch")
        stamps = result.get("timestamp") or []
        quote = result["indicators"]["quote"][0] if stamps else {}
        rows = zip(stamps, quote.get("open", []), quote.get("high", []), quote.get("low", []),
                   quote.get("close", []), quote.get("volume", []))
    except (KeyError, IndexError, TypeError, AttributeError, DataError):
        raise DataError(symbol + ": market data is unavailable from the FOREX/stock source") from None
    try:
        session_end = meta["currentTradingPeriod"]["regular"]["end"]
        session_end = session_end * 1000 if type(session_end) is int else None
    except (KeyError, TypeError):
        session_end = None
    bars, previous = [], None
    for stamp, o, h, l, c, v in rows:
        if type(stamp) is not int or None in (o, h, l, c):
            continue
        start = stamp * 1000
        if session_end is not None and start >= session_end:
            continue
        if start % base_interval or start + base_interval - 1 >= now:
            continue
        if previous is not None and start <= previous:
            continue
        try:
            o, h, l, c = (finite(x, "OHLC", 1e-15) for x in (o, h, l, c))
            v = finite(v or 0, "volume", 0)
        except DataError:
            continue
        # The vendor rounds prices independently; widen the range instead of dropping the bar.
        h, l = max(h, o, c), min(l, o, c)
        bars.append(Candle(start, o, h, l, c, v, base_interval))
        previous = start
    if traded_volume and len(bars) > 1 and bars[-1].v == 0 and bars[-1].h == bars[-1].l and bars[-2].v > 0:
        bars.pop()
    return meta, bars


class YahooMarketData:
    """Provider protocol twin of ``BinanceSpotMarketData`` for session-based markets."""
    asset_classes = (FOREX, STOCK)
    candle_source = {"venue": "Yahoo Finance", "volume": "vendor_reported", "completed_only": True}

    def __init__(self, session=None, *, monotonic=time.monotonic, wall_clock=time.time):
        self.session = session if session is not None else requests.Session()
        self.session.trust_env = False
        self.session.headers["User-Agent"] = "Mozilla/5.0 (compatible; MarketData)"
        self.monotonic, self.wall_clock = monotonic, wall_clock
        self.lock = threading.RLock()
        self._clocks = {}
        self._cache = {}
        self._meta = {}
        self._classes = {}

    # -- transport -----------------------------------------------------
    def _chart(self, symbol, interval, span):
        try:
            response = self.session.get("https://query1.finance.yahoo.com/v8/finance/chart/" + symbol,
                                        params={"interval": interval, "range": span, "includePrePost": "false"},
                                        timeout=(4, 10), allow_redirects=False)
            if response.status_code == 404:
                raise LookupError
            if response.status_code != 200:
                raise DataError("status")
            return response.json()
        except LookupError:
            raise DataError(symbol + ": not listed by the FOREX/stock data source") from None
        except Exception:
            raise DataError("FOREX/stock market data is unavailable") from None

    def now(self):
        return int(self.wall_clock() * 1000)

    # -- catalog -------------------------------------------------------
    def set_classes(self, classes):
        with self.lock:
            self._classes = dict(classes)

    def _class(self, pair, asset_class=None):
        kind = asset_class or self._classes.get(pair)
        if kind not in self.asset_classes:
            raise DataError(pair + ": choose FOREX or Stock as this pair's asset class")
        return kind

    def _instrument(self, pair, asset_class=None):
        pair = normalise_pair(pair)
        kind = self._class(pair, asset_class)
        symbol = vendor_symbol(pair, kind)
        with self.lock:
            cached = self._meta.get((pair, kind))
            if cached and 0 <= self.monotonic() - cached[0] < 300:
                return cached[1]
            meta, _ = parse_chart(self._chart(symbol, "1d", "5d"), symbol, 86_400_000, self.now())
            quote = pair.split("/")[1]
            kind_seen = str(meta.get("instrumentType", "")).upper()
            if kind == FOREX and kind_seen != "CURRENCY":
                raise DataError(pair + ": not a FOREX pair at the data source")
            if kind == STOCK and kind_seen not in STOCK_TYPES:
                raise DataError(pair + ": not a listed stock or ETF at the data source")
            currency = meta.get("currency")
            if currency != quote:
                # Exact match only: pence-quoted listings (GBp) are not relabelled as GBP.
                raise DataError(f"{pair}: the data source quotes this instrument in {currency}, not {quote}")
            info = {"pair": pair, "symbol": symbol, "asset_class": kind,
                    "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
                    "price_hint": meta.get("priceHint")}
            self._meta[(pair, kind)] = (self.monotonic(), info)
            return info

    def available_pairs(self, asset_class=None):
        kinds = [asset_class] if asset_class else self.asset_classes
        return sorted(pair for kind in kinds for pair in SUGGESTED.get(kind, []))

    def supports_pair(self, pair, asset_class=None):
        try:
            self._instrument(pair, asset_class)
            return True
        except DataError:
            return False

    def validate_pair(self, pair, asset_class=None):
        return self._instrument(pair, asset_class)["pair"]

    def clock(self, pair):
        # Lock-free: dashboard snapshots ask for clocks while a scan holds the data lock.
        return self._clocks.setdefault(normalise_pair(pair), SessionClock())

    def source_metadata(self, pair, interval_ms, now=None):
        info = self._instrument(pair)
        plan = self._plan(info, interval_ms)
        return {**self.candle_source, "market": info["asset_class"], "pair": info["pair"], "symbol": info["pair"],
                "quote_asset": info["pair"].split("/")[1], "instrument": info["symbol"],
                "exchange": info["exchange"], "source_key": "yahoo-" + info["symbol"],
                "interval_ms": interval_ms, "sessions": "vendor_observed",
                "aggregation": "native" if plan[2] == interval_ms else
                f"completed {plan[2] // 60000}m bars on the UTC grid"}

    # -- candles -------------------------------------------------------
    def _plan(self, info, interval_ms):
        if info["asset_class"] == FOREX and interval_ms in FOREX_HOURLY:
            return FOREX_HOURLY[interval_ms]
        if interval_ms not in PLANS:
            raise DataError("Unsupported FOREX/stock candle interval")
        return PLANS[interval_ms]

    def candles(self, pair, interval_ms, now):
        info = self._instrument(pair)
        if type(now) is not int or now < 0:
            raise DataError("Invalid observation time")
        wall = self.now()
        if abs(wall - now) > 30000:
            raise DataError("Observation clock disagrees with the FOREX/stock data clock")
        vendor_interval, span, base = self._plan(info, interval_ms)
        key = (info["pair"], interval_ms)
        clock = self.clock(info["pair"])
        with self.lock:
            cached = self._cache.get(key)
            tick = self.monotonic()
            if cached and cached["bucket"] == now // interval_ms and (
                    cached["current"] or tick - cached["fetched"] < 60):
                clock.record(interval_ms, cached["bars"][-1].end, now)
                return list(cached["bars"])
            meta, base_bars = parse_chart(self._chart(info["symbol"], vendor_interval, span),
                                          info["symbol"], base, now,
                                          traded_volume=info["asset_class"] == STOCK)
            bars = [bar for bar in aggregate(base_bars, interval_ms) if bar.end < now][-MAX_BARS:]
            if len(bars) < MIN_BARS:
                raise DataError(f"{info['pair']}: not enough completed {interval_ms // 60000}m history")
            traded = meta.get("regularMarketTime")
            if type(traded) is int and base_bars:
                # A trade inside a base bar that closed moments ago means the vendor has
                # not published it yet. Closing-auction prints never get a bar, so the
                # wait is bounded instead of blocking the whole closed period.
                bucket = traded * 1000 // base * base
                if 0 <= now - (bucket + base) < 120_000 and base_bars[-1].t < bucket:
                    raise DataError("Latest completed FOREX/stock candle is missing")
            grid_previous = now // interval_ms * interval_ms - interval_ms
            self._cache[key] = {"bars": bars, "bucket": now // interval_ms, "fetched": tick,
                                "current": bars[-1].t == grid_previous and base_bars[-1].end >= bars[-1].end}
            clock.record(interval_ms, bars[-1].end, now)
            return list(bars)

    chart_candles = candles

    def history(self, pair, interval_ms, start_ms, end_ms):
        bars = self.candles(pair, interval_ms, self.now())
        return [bar for bar in bars if start_ms <= bar.t and bar.end < end_ms]

    def reset_candle_cache(self):
        with self.lock:
            self._cache.clear()
            for clock in self._clocks.values():
                clock.clear()

    # -- quotes --------------------------------------------------------
    def quotes(self, pairs):
        result = {}
        for raw_pair in pairs:
            info = self._instrument(raw_pair)
            started = self.monotonic()
            now = self.now()
            meta, _ = parse_chart(self._chart(info["symbol"], "1m", "1d"), info["symbol"], M1, now)
            price = finite(meta.get("regularMarketPrice"), "last price", 1e-15)
            traded = meta.get("regularMarketTime")
            traded_ms = traded * 1000 if type(traded) is int else None
            if self.monotonic() - started > 5:
                raise DataError("FOREX/stock quote request is stale")
            # A quiet market still has a last price; thirty silent minutes reads as closed.
            is_open = traded_ms is not None and -60_000 <= now - traded_ms <= 1_800_000
            result[raw_pair] = {"bid": price, "ask": price, "last": price, "asof_ms": now,
                                "symbol": info["pair"], "source": "Yahoo Finance last price",
                                "quote_kind": "last_price", "synthetic": False, "executable": False,
                                "spread_observed": False, "last_trade_ms": traded_ms,
                                "market_state": "open" if is_open else "closed"}
        return result

    def close(self):
        with self.lock:
            self._cache.clear()
            self._meta.clear()
            self.session.close()


__all__ = ["YahooMarketData", "aggregate", "parse_chart", "vendor_symbol", "SUGGESTED"]
