"""FOREX and stock assets: session clocks, the Yahoo feed, routing and settings.

Everything here runs on fakes; no test opens a network connection.
"""
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from adaptive_crypto import asset_class as classes
from adaptive_crypto import market_calendar
from adaptive_crypto.core import H4, M5, Candle, DataError, Rules, load_settings, validate_candles
from adaptive_crypto.market_calendar import CONTINUOUS, ContinuousClock, SessionClock, use_clock
from adaptive_crypto.market_feed import DashboardMarketData
from adaptive_crypto.perky_smc import run_perky_strategy
from adaptive_crypto.settings_editor import validate_document
from adaptive_crypto.take_profit_alerts import fresh_quote
from adaptive_crypto.yahoo_market_data import YahooMarketData, aggregate, parse_chart, vendor_symbol

M1, M30, H1, D1 = 60_000, 1_800_000, 3_600_000, 86_400_000
GRID = 1_800_000_000_000 // H4 * H4
NOW = GRID + 1000


def bar(start, interval=H1, price=100.0, volume=5.0):
    return Candle(start, price, price + 1, price - 1, price + 0.5, volume, interval)


def gapped(count=120, interval=H1, last_start=GRID - 6 * H1, gap_after=60, gap=48):
    """Ascending completed bars with one closed-session hole of ``gap`` intervals."""
    starts = [last_start - (count - 1 - i) * interval - (gap * interval if i < gap_after else 0)
              for i in range(count)]
    return [bar(start, interval, 100.0 + (i % 7)) for i, start in enumerate(starts)]


# ---------------------------------------------------------------- market_calendar
class ContinuousClockTests(unittest.TestCase):
    def test_latest_close_is_previous_utc_boundary(self):
        clock = ContinuousClock()
        self.assertFalse(clock.sessioned)
        self.assertEqual(clock.latest_close(NOW, H4), GRID - 1)
        self.assertEqual(clock.latest_close(GRID, H4), GRID - 1)
        self.assertEqual(clock.latest_close(GRID - 1, H4), GRID - H4 - 1)
        self.assertEqual(clock.latest_close(GRID + H1 + 5, H1), GRID + H1 - 1)

    def test_follows_requires_exactly_one_interval(self):
        clock = ContinuousClock()
        self.assertTrue(clock.follows(GRID, GRID + H1, H1))
        for start in (GRID, GRID + 2 * H1, GRID - H1, GRID + H1 + 1):
            self.assertFalse(clock.follows(GRID, start, H1))

    def test_module_helpers_default_to_the_continuous_clock(self):
        self.assertIs(market_calendar.active(), CONTINUOUS)
        self.assertFalse(market_calendar.sessioned())
        self.assertEqual(market_calendar.latest_close(NOW, H1), GRID - 1)
        self.assertEqual(market_calendar.latest_start(NOW, H1), GRID - H1)
        self.assertTrue(market_calendar.follows(GRID, GRID + H1, H1))
        self.assertFalse(market_calendar.follows(GRID, GRID + 3 * H1, H1))


class SessionClockTests(unittest.TestCase):
    def setUp(self):
        self.clock = SessionClock()
        self.last_end = GRID - 5 * H1 - 1

    def test_unrecorded_interval_falls_back_to_the_grid(self):
        self.assertTrue(self.clock.sessioned)
        self.assertEqual(self.clock.latest_close(NOW, H1), GRID - 1)

    def test_record_is_honoured_inside_the_same_bucket(self):
        self.clock.record(H1, self.last_end, NOW)
        self.assertEqual(self.clock.latest_close(NOW, H1), self.last_end)
        self.assertEqual(self.clock.latest_close(GRID + H1 - 1, H1), self.last_end)
        with use_clock(self.clock):
            self.assertEqual(market_calendar.latest_close(NOW, H1), self.last_end)
            self.assertEqual(market_calendar.latest_start(NOW, H1), self.last_end - H1 + 1)

    def test_record_expires_when_the_bucket_rolls(self):
        self.clock.record(H1, self.last_end, NOW)
        self.assertEqual(self.clock.latest_close(GRID + H1, H1), GRID + H1 - 1)
        self.assertEqual(self.clock.latest_close(GRID + 3 * H1 + 7, H1), GRID + 3 * H1 - 1)

    def test_record_is_per_interval(self):
        self.clock.record(H1, self.last_end, NOW)
        self.assertEqual(self.clock.latest_close(NOW, H4), GRID - 1)
        self.assertEqual(self.clock.latest_close(NOW, M5), GRID - 1)

    def test_future_observation_or_unfinished_bar_is_ignored(self):
        self.clock.record(H1, self.last_end, NOW + 5)
        self.assertEqual(self.clock.latest_close(NOW, H1), GRID - 1)
        self.clock.record(H1, GRID + H1 - 1, NOW)  # a bar that cannot be complete yet
        self.assertEqual(self.clock.latest_close(NOW, H1), GRID - 1)

    def test_clear_forgets_observations(self):
        self.clock.record(H1, self.last_end, NOW)
        self.clock.clear()
        self.assertEqual(self.clock.latest_close(NOW, H1), GRID - 1)

    def test_follows_allows_session_gaps_but_not_disorder(self):
        self.assertTrue(self.clock.follows(GRID, GRID + H1, H1))
        self.assertTrue(self.clock.follows(GRID, GRID + 65 * H1, H1))
        for start in (GRID, GRID - H1, GRID + H1 + 1, GRID + M30):
            self.assertFalse(self.clock.follows(GRID, start, H1))


class UseClockTests(unittest.TestCase):
    def test_nested_clocks_restore_in_order(self):
        outer, inner = SessionClock(), SessionClock()
        with use_clock(outer):
            self.assertIs(market_calendar.active(), outer)
            self.assertTrue(market_calendar.sessioned())
            with use_clock(inner):
                self.assertIs(market_calendar.active(), inner)
            self.assertIs(market_calendar.active(), outer)
            with use_clock(None):
                self.assertIs(market_calendar.active(), CONTINUOUS)
            self.assertIs(market_calendar.active(), outer)
        self.assertIs(market_calendar.active(), CONTINUOUS)

    def test_clock_is_restored_after_an_exception(self):
        outer = SessionClock()
        with use_clock(outer):
            with self.assertRaises(RuntimeError):
                with use_clock(SessionClock()):
                    raise RuntimeError("scan failed")
            self.assertIs(market_calendar.active(), outer)
        with self.assertRaises(DataError):
            with use_clock(outer):
                raise DataError("feed failed")
        self.assertIs(market_calendar.active(), CONTINUOUS)

    def test_active_clock_does_not_leak_into_other_threads(self):
        seen = []
        with use_clock(SessionClock()):
            worker = threading.Thread(target=lambda: seen.append(market_calendar.active()))
            worker.start()
            worker.join()
        self.assertEqual(seen, [CONTINUOUS])


# ---------------------------------------------------------------- core.validate_candles
class ValidateCandlesTests(unittest.TestCase):
    def setUp(self):
        self.bars = gapped()
        self.clock = SessionClock()

    def test_gap_is_rejected_under_the_default_clock(self):
        with self.assertRaisesRegex(DataError, "missing candles"):
            validate_candles(self.bars, H1, NOW, fresh=False)

    def test_gap_is_accepted_under_a_session_clock(self):
        self.clock.record(H1, self.bars[-1].end, NOW)
        with use_clock(self.clock):
            self.assertIs(validate_candles(self.bars, H1, NOW, fresh=False), self.bars)
            self.assertIs(validate_candles(self.bars, H1, NOW, minimum=100), self.bars)
        with self.assertRaisesRegex(DataError, "missing candles"):
            validate_candles(self.bars, H1, NOW, fresh=False)

    def test_session_clock_still_rejects_disorder_and_misalignment(self):
        with use_clock(self.clock):
            with self.assertRaisesRegex(DataError, "Duplicate, unordered"):
                validate_candles(self.bars[:5] + self.bars[4:], H1, NOW, fresh=False)
            with self.assertRaisesRegex(DataError, "Duplicate, unordered"):
                validate_candles(list(reversed(self.bars)), H1, NOW, fresh=False)
            with self.assertRaisesRegex(DataError, "alignment"):
                validate_candles([bar(GRID - 3 * H1 + M30)], H1, NOW, fresh=False)
            with self.assertRaisesRegex(DataError, "uncompleted"):
                validate_candles([bar(GRID)], H1, NOW, fresh=False)

    def test_freshness_follows_the_recorded_bar(self):
        self.clock.record(H1, self.bars[-1].end, NOW)
        with use_clock(self.clock):
            validate_candles(self.bars, H1, NOW)
            with self.assertRaisesRegex(DataError, "stale"):
                validate_candles(self.bars[:-1], H1, NOW)
            # The observation belongs to this bucket only; the next hour reads stale.
            with self.assertRaisesRegex(DataError, "stale"):
                validate_candles(self.bars, H1, NOW + H1)

    def test_freshness_without_an_observation_fails_closed(self):
        with use_clock(self.clock):
            with self.assertRaisesRegex(DataError, "stale"):
                validate_candles(self.bars, H1, NOW)
            self.clock.record(H1, self.bars[-1].end, NOW - H1)
            with self.assertRaisesRegex(DataError, "stale"):
                validate_candles(self.bars, H1, NOW)

    def test_default_clock_freshness_is_unchanged(self):
        bars = [bar(GRID - (50 - i) * H1) for i in range(50)]
        validate_candles(bars, H1, NOW)
        validate_candles(bars[:-1], H1, NOW)  # one interval plus five seconds of slack
        with self.assertRaisesRegex(DataError, "stale"):
            validate_candles(bars[:-2], H1, NOW)


# ---------------------------------------------------------------- perky_smc
class PerkySessionTests(unittest.TestCase):
    def test_gapped_series_needs_a_session_clock(self):
        bars = gapped(count=160)
        with self.assertRaisesRegex(DataError, "missing Perky SMC candles"):
            run_perky_strategy(bars, NOW)
        with use_clock(SessionClock()):
            snapshot = run_perky_strategy(bars, NOW)
        self.assertIsNotNone(snapshot)
        with self.assertRaisesRegex(DataError, "missing Perky SMC candles"):
            run_perky_strategy(bars, NOW)

    def test_session_clock_still_rejects_duplicates(self):
        bars = gapped(count=160)
        with use_clock(SessionClock()):
            with self.assertRaisesRegex(DataError, "Duplicate, unordered"):
                run_perky_strategy(bars[:80] + bars[79:], NOW)

    def test_contiguous_series_gives_the_same_result_under_both_clocks(self):
        bars = [bar(GRID - (160 - i) * H1, H1, 100.0 + (i % 7)) for i in range(160)]
        plain = run_perky_strategy(bars, NOW)
        with use_clock(SessionClock()):
            sessioned = run_perky_strategy(bars, NOW)
        self.assertEqual(plain, sessioned)


# ---------------------------------------------------------------- yahoo_market_data
def chart(symbol, starts=(), *, kind="EQUITY", currency="USD", price=101.25, traded_ms=None,
          meta_symbol=None, rows=None):
    """One vendor chart body. ``rows`` overrides the generated (stamp, o, h, l, c, v) tuples."""
    if rows is None:
        rows = [(start // 1000, 100.0 + i % 5, 102.0 + i % 5, 99.0 + i % 5, 101.0 + i % 5, 10 + i)
                for i, start in enumerate(starts)]
    meta = {"symbol": meta_symbol or symbol, "instrumentType": kind, "currency": currency,
            "regularMarketPrice": price, "exchangeName": "TST", "fullExchangeName": "Test Exchange",
            "priceHint": 2}
    if traded_ms is not None:
        meta["regularMarketTime"] = traded_ms // 1000
    result = {"meta": meta}
    if rows:
        columns = list(zip(*rows))
        result["timestamp"] = list(columns[0])
        result["indicators"] = {"quote": [dict(zip(("open", "high", "low", "close", "volume"),
                                                    (list(column) for column in columns[1:])))]}
    else:
        result["indicators"] = {"quote": [{}]}
    return {"chart": {"result": [result], "error": None}}


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code, self.body = status, body

    def json(self):
        if self.body is None:
            raise ValueError("no body")
        return self.body


class FakeSession:
    """requests-like session answering from a {(symbol, vendor interval): body or status} table."""
    def __init__(self, table=None):
        self.headers, self.trust_env = {}, True
        self.table = dict(table or {})
        self.calls, self.closed = [], False

    def get(self, url, params=None, timeout=None, allow_redirects=True):
        prefix = "https://query1.finance.yahoo.com/v8/finance/chart/"
        if not url.startswith(prefix):
            raise AssertionError("unexpected URL " + url)
        symbol = url[len(prefix):]
        self.calls.append((symbol, params["interval"], params["range"], allow_redirects, timeout))
        answer = self.table.get((symbol, params["interval"]), 404)
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(answer) if isinstance(answer, int) else FakeResponse(200, answer)

    def fetched(self, symbol, interval):
        return sum(1 for call in self.calls if call[:2] == (symbol, interval))

    def close(self):
        self.closed = True


def provider(table, classes_by_pair, now=NOW):
    session = FakeSession(table)
    feed = YahooMarketData(session, monotonic=lambda: 1000.0, wall_clock=lambda: now / 1000)
    feed.set_classes(classes_by_pair)
    return feed, session


class VendorSymbolTests(unittest.TestCase):
    def test_forex_and_stock_mapping(self):
        self.assertEqual(vendor_symbol("EUR/USD", "forex"), "EURUSD=X")
        self.assertEqual(vendor_symbol("usd-jpy", "forex"), "USDJPY=X")
        self.assertEqual(vendor_symbol("AAPL/USD", "stock"), "AAPL")
        self.assertEqual(vendor_symbol(" spy / usd ", "stock"), "SPY")

    def test_malformed_pairs_and_foreign_classes_are_rejected(self):
        for pair, kind, message in [
                ("XAUT/USD", "forex", "three-letter"), ("EUR/USDT", "forex", "three-letter"),
                ("EU1/USD", "forex", "three-letter"), ("AAPL/USDT", "stock", "TICKER/CURRENCY"),
                ("AAPL/US1", "stock", "TICKER/CURRENCY"), ("BTC/USD", "crypto", "FOREX and stocks only"),
                ("BTC/USD", None, "FOREX and stocks only"), ("AAPL", "stock", "pair")]:
            with self.subTest(pair=pair, kind=kind), self.assertRaisesRegex(DataError, message):
                vendor_symbol(pair, kind)


class ParseChartTests(unittest.TestCase):
    def test_null_misaligned_and_forming_rows_are_dropped(self):
        t = GRID - 6 * M30
        rows = [
            (t // 1000, 100, 102, 99, 101, 10),
            ((t + M30) // 1000, None, None, None, None, None),       # vendor hole
            ((t + 2 * M30) // 1000, 101, 103, 100, None, 7),         # partly null
            ((t + 3 * M30 + 60_000) // 1000, 101, 103, 100, 102, 7),  # off the 30m grid
            ((t + 4 * M30) // 1000, 102, 104, 101, 103, None),       # no volume reported
            ((t + 4 * M30) // 1000, 102, 104, 101, 103, 9),          # duplicate stamp
            ((t + 2 * M30) // 1000, 102, 104, 101, 103, 9),          # out of order
            (float((t + 5 * M30) // 1000), 102, 104, 101, 103, 9),   # non-integer stamp
            ((t + 5 * M30) // 1000, 103, 105, 102, "NaN", 9),        # non-finite price
            (GRID // 1000, 103, 105, 102, 104, 3),                   # still forming at NOW
        ]
        meta, bars = parse_chart(chart("AAPL", rows=rows), "AAPL", M30, NOW)
        self.assertEqual(meta["currency"], "USD")
        self.assertEqual([b.t for b in bars], [t, t + 4 * M30])
        self.assertEqual((bars[0].o, bars[0].h, bars[0].l, bars[0].c, bars[0].v), (100, 102, 99, 101, 10))
        self.assertEqual(bars[1].v, 0)
        self.assertTrue(all(b.interval == M30 and b.end < NOW for b in bars))

    def test_last_bar_is_kept_once_it_has_closed(self):
        rows = [((GRID - M30) // 1000, 100, 102, 99, 101, 10), (GRID // 1000, 101, 103, 100, 102, 4)]
        body = chart("AAPL", rows=rows)
        self.assertEqual(len(parse_chart(body, "AAPL", M30, GRID + M30 - 1)[1]), 1)
        self.assertEqual(len(parse_chart(body, "AAPL", M30, GRID + M30)[1]), 2)

    def test_independently_rounded_range_is_widened(self):
        rows = [((GRID - M30) // 1000, 100.0, 100.4, 99.9, 100.5, 1), ((GRID - 2 * M30) // 1000, 1, 1, 1, 1, 1)]
        _, bars = parse_chart(chart("AAPL", rows=rows[:1]), "AAPL", M30, NOW)
        self.assertEqual((bars[0].h, bars[0].l), (100.5, 99.9))

    def test_usd_base_pairs_use_the_vendor_short_name(self):
        body = chart("USDJPY=X", [GRID - H1], kind="CURRENCY", currency="JPY", meta_symbol="JPY=X")
        meta, bars = parse_chart(body, "USDJPY=X", H1, NOW)
        self.assertEqual((meta["symbol"], len(bars)), ("JPY=X", 1))

    def test_malformed_or_foreign_bodies_are_unavailable(self):
        good = chart("AAPL", [GRID - M30])
        for body in [None, {}, {"chart": {"result": None, "error": {"code": "Not Found"}}},
                     {"chart": {"result": [], "error": None}}, chart("MSFT", [GRID - M30]),
                     {"chart": {"result": [{"meta": good["chart"]["result"][0]["meta"], "timestamp": [1]}]}}]:
            with self.subTest(body=body), self.assertRaisesRegex(DataError, "AAPL: market data is unavailable"):
                parse_chart(body, "AAPL", M30, NOW)

    def test_empty_chart_yields_meta_without_bars(self):
        meta, bars = parse_chart(chart("AAPL"), "AAPL", D1, NOW)
        self.assertEqual((meta["instrumentType"], bars), ("EQUITY", []))


class AggregateTests(unittest.TestCase):
    def test_builds_utc_grid_buckets(self):
        t = GRID - 2 * H1
        base = [Candle(t, 10, 12, 9, 11, 1, M30), Candle(t + M30, 11, 15, 10, 14, 2, M30),
                Candle(t + H1 + M30, 14, 14.5, 8, 9, 4, M30)]  # half-hour session open
        bars = aggregate(base, H1)
        self.assertEqual(bars, [Candle(t, 10, 15, 9, 14, 3, H1), Candle(t + H1, 14, 14.5, 8, 9, 4, H1)])
        self.assertEqual(bars[0].end, t + H1 - 1)

    def test_four_hour_buckets_follow_utc_not_the_session_open(self):
        open_ms = GRID - H4 + 3 * H1 + M30  # opens thirty minutes before a 4H boundary
        base = [Candle(open_ms + i * M30, 10 + i, 11 + i, 9 + i, 10.5 + i, 1, M30) for i in range(4)]
        bars = aggregate(base, H4)
        self.assertEqual([b.t for b in bars], [GRID - H4, GRID])
        self.assertEqual((bars[0].o, bars[0].c, bars[0].v), (10, 10.5, 1))
        self.assertEqual((bars[1].o, bars[1].h, bars[1].l, bars[1].c, bars[1].v), (11, 14, 10, 13.5, 3))

    def test_native_interval_and_empty_input_pass_through(self):
        base = [Candle(GRID - H1, 1, 2, 1, 2, 1, H1)]
        copy = aggregate(base, H1)
        self.assertEqual(copy, base)
        self.assertIsNot(copy, base)
        self.assertEqual(aggregate([], H1), [])


EURUSD = {"EUR/USD": "forex"}
AAPL = {"AAPL/USD": "stock"}


def meta_only(symbol, **kwargs):
    return chart(symbol, **kwargs)


class YahooValidatePairTests(unittest.TestCase):
    def test_forex_and_stock_are_confirmed_and_cached(self):
        feed, session = provider({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="CURRENCY"),
                                  ("SPY", "1d"): meta_only("SPY", kind="ETF")}, {})
        self.assertFalse(session.trust_env)
        self.assertEqual(feed.validate_pair("eur/usd", "forex"), "EUR/USD")
        self.assertEqual(feed.validate_pair("SPY/USD", "stock"), "SPY/USD")
        self.assertTrue(feed.supports_pair("EUR/USD", "forex"))
        self.assertEqual(session.fetched("EURUSD=X", "1d"), 1)
        self.assertFalse(session.calls[0][3])  # redirects are never followed

    def test_class_comes_from_set_classes_when_not_given(self):
        feed, _ = provider({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="CURRENCY")}, EURUSD)
        self.assertEqual(feed.validate_pair("EUR/USD"), "EUR/USD")
        with self.assertRaisesRegex(DataError, "choose FOREX or Stock"):
            feed.validate_pair("GBP/USD")
        with self.assertRaisesRegex(DataError, "choose FOREX or Stock"):
            feed.validate_pair("EUR/USD", "crypto")

    def test_currency_mismatch(self):
        feed, _ = provider({("AAPL", "1d"): meta_only("AAPL", currency="EUR"),
                            ("VOD", "1d"): meta_only("VOD", currency="GBp")}, {})
        with self.assertRaisesRegex(DataError, "AAPL/USD: the data source quotes this instrument in EUR, not USD"):
            feed.validate_pair("AAPL/USD", "stock")
        with self.assertRaisesRegex(DataError, "in GBp, not GBP"):
            feed.validate_pair("VOD/GBP", "stock")
        self.assertFalse(feed.supports_pair("AAPL/USD", "stock"))

    def test_wrong_instrument_type(self):
        feed, _ = provider({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="EQUITY"),
                            ("EUR", "1d"): meta_only("EUR", kind="CURRENCY"),
                            ("BTC", "1d"): meta_only("BTC", kind="CRYPTOCURRENCY"),
                            ("ES", "1d"): meta_only("ES", kind="FUTURE")}, {})
        with self.assertRaisesRegex(DataError, "EUR/USD: not a FOREX pair"):
            feed.validate_pair("EUR/USD", "forex")
        for pair in ("EUR/USD", "BTC/USD", "ES/USD"):
            with self.subTest(pair=pair), self.assertRaisesRegex(DataError, "not a listed stock or ETF"):
                feed.validate_pair(pair, "stock")

    def test_unlisted_symbol_and_transport_failures(self):
        feed, session = provider({("DOWN", "1d"): 503, ("MOVED", "1d"): 302,
                                  ("BOOM", "1d"): ConnectionError("secret proxy detail")}, {})
        with self.assertRaisesRegex(DataError, "NOPE: not listed by the FOREX/stock data source"):
            feed.validate_pair("NOPE/USD", "stock")
        for pair in ("DOWN/USD", "MOVED/USD", "BOOM/USD"):
            with self.subTest(pair=pair), self.assertRaises(DataError) as caught:
                feed.validate_pair(pair, "stock")
            self.assertEqual(str(caught.exception), "FOREX/stock market data is unavailable")
        self.assertFalse(feed.supports_pair("NOPE/USD", "stock"))
        # Failures are not cached: every attempt asked the vendor again.
        self.assertEqual(session.fetched("NOPE", "1d"), 2)


class YahooCandleTests(unittest.TestCase):
    def forex(self, last_start=GRID - H1, count=80, traded_ms=None, forming=True):
        starts = [bar.t for bar in gapped(count, H1, last_start, gap_after=40, gap=48)]
        if forming:
            starts.append(GRID)
        return provider({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="CURRENCY"),
                         ("EURUSD=X", "60m"): chart("EURUSD=X", starts, kind="CURRENCY",
                                                    traded_ms=traded_ms)}, EURUSD)

    def stock(self, last_hour=GRID - 3 * H1, hours=40, traded_ms=None):
        """30m bars for ``hours`` UTC hours ending at ``last_hour``, minus a six-hour closure."""
        starts = []
        for back in range(hours + 6, 0, -1):
            if 20 < back <= 26:
                continue
            hour = last_hour - (back - 1) * H1
            starts += [hour, hour + M30]
        table = {("AAPL", "1d"): meta_only("AAPL"), ("AAPL", "30m"): chart("AAPL", starts, traded_ms=traded_ms)}
        return provider(table, AAPL) + (starts,)

    def test_forex_hourly_is_native_and_drops_the_forming_bar(self):
        feed, session = self.forex()
        bars = feed.candles("EUR/USD", H1, NOW)
        self.assertEqual(len(bars), 80)
        self.assertEqual((bars[-1].t, bars[-1].end), (GRID - H1, GRID - 1))
        self.assertTrue(all(b.interval == H1 and b.t % H1 == 0 for b in bars))
        self.assertEqual(bars[40].t - bars[39].t, 49 * H1)  # the weekend stays a gap
        self.assertEqual([call[:3] for call in session.calls if call[1] != "1d"], [("EURUSD=X", "60m", "6mo")])
        self.assertEqual(feed.source_metadata("EUR/USD", H1)["aggregation"], "native")
        self.assertEqual(feed.source_metadata("EUR/USD", H1)["market"], "forex")
        self.assertIs(feed.chart_candles.__func__, feed.candles.__func__)

    def test_forex_four_hour_is_aggregated_from_hourly(self):
        feed, session = self.forex(count=200)
        bars = feed.candles("EUR/USD", H4, NOW)
        self.assertEqual(session.calls[-1][:3], ("EURUSD=X", "60m", "2y"))
        self.assertTrue(all(b.interval == H4 and b.t % H4 == 0 for b in bars))
        self.assertEqual(bars[-1].t, GRID - H4)
        self.assertGreaterEqual(len(bars), 30)

    def test_closed_market_records_the_last_bar_on_the_session_clock(self):
        last = GRID - 30 * H1
        feed, _ = self.forex(last_start=last, traded_ms=last + H1 - 5000, forming=False)
        clock = feed.clock("EUR/USD")
        self.assertIsInstance(clock, SessionClock)
        self.assertIs(feed.clock("eur-usd"), clock)
        self.assertEqual(clock.latest_close(NOW, H1), GRID - 1)
        bars = feed.candles("EUR/USD", H1, NOW)
        self.assertEqual(bars[-1].t, last)
        self.assertEqual(clock.latest_close(NOW, H1), bars[-1].end)
        self.assertEqual(clock.latest_close(NOW, H4), GRID - 1)
        with use_clock(clock):
            validate_candles(bars, H1, NOW, minimum=30)
            self.assertIsNotNone(run_perky_strategy(bars, NOW))
        with self.assertRaises(DataError):
            validate_candles(bars, H1, NOW, minimum=30)

    def test_stock_hourly_is_aggregated_from_thirty_minute_bars(self):
        feed, session, starts = self.stock(traded_ms=GRID - 2 * H1 - 1000)
        bars = feed.candles("AAPL/USD", H1, NOW)
        self.assertEqual(session.calls[-1][:3], ("AAPL", "30m", "60d"))
        self.assertEqual(len(bars), 40)
        self.assertEqual(bars[-1].t, GRID - 3 * H1)
        self.assertTrue(all(b.interval == H1 and b.t % H1 == 0 for b in bars))
        # Each hour is first-open / last-close / summed volume of its two half hours.
        _, base = parse_chart(session.table[("AAPL", "30m")], "AAPL", M30, NOW)
        first, second = base[-2], base[-1]
        self.assertEqual((bars[-1].o, bars[-1].c, bars[-1].v), (first.o, second.c, first.v + second.v))
        self.assertEqual((bars[-1].h, bars[-1].l), (max(first.h, second.h), min(first.l, second.l)))
        self.assertEqual(sum(b.v for b in bars), sum(b.v for b in base))
        gaps = [b.t - a.t for a, b in zip(bars, bars[1:]) if b.t - a.t != H1]
        self.assertEqual(gaps, [7 * H1])
        clock = feed.clock("AAPL/USD")
        self.assertEqual(clock.latest_close(NOW, H1), bars[-1].end)
        with use_clock(clock):
            validate_candles(bars, H1, NOW, minimum=30)
        meta = feed.source_metadata("AAPL/USD", H1)
        self.assertEqual((meta["market"], meta["instrument"], meta["quote_asset"]), ("stock", "AAPL", "USD"))
        self.assertIn("30m bars", meta["aggregation"])

    def test_stock_four_hour_and_native_thirty_minute(self):
        feed, session, starts = self.stock(hours=200)
        four = feed.candles("AAPL/USD", H4, NOW)
        self.assertTrue(all(b.interval == H4 and b.t % H4 == 0 for b in four))
        self.assertGreaterEqual(len(four), 30)
        half = feed.candles("AAPL/USD", M30, NOW)
        self.assertEqual([b.t for b in half], starts)
        self.assertEqual(feed.source_metadata("AAPL/USD", M30)["aggregation"], "native")

    def test_same_bucket_is_served_from_cache_and_recorded_again(self):
        feed, session = self.forex(last_start=GRID - 30 * H1, forming=False)
        first = feed.candles("EUR/USD", H1, NOW)
        feed.clock("EUR/USD").clear()
        again = feed.candles("EUR/USD", H1, NOW + 2000)
        self.assertEqual(first, again)
        self.assertIsNot(first, again)
        self.assertEqual(session.fetched("EURUSD=X", "60m"), 1)
        self.assertEqual(feed.clock("EUR/USD").latest_close(NOW + 2000, H1), first[-1].end)
        feed.reset_candle_cache()
        self.assertEqual(feed.clock("EUR/USD").latest_close(NOW, H1), GRID - 1)
        feed.candles("EUR/USD", H1, NOW)
        self.assertEqual(session.fetched("EURUSD=X", "60m"), 2)

    def test_missing_latest_bar_while_the_market_trades_is_an_error(self):
        # The vendor says a trade printed in the hour before GRID but has no bar for it.
        feed, _ = self.forex(last_start=GRID - 2 * H1, traded_ms=GRID - 1000, forming=False)
        with self.assertRaisesRegex(DataError, "Latest completed FOREX/stock candle is missing"):
            feed.candles("EUR/USD", H1, NOW)

    def test_guards(self):
        feed, _ = self.forex(count=20)
        with self.assertRaisesRegex(DataError, "not enough completed 60m history"):
            feed.candles("EUR/USD", H1, NOW)
        with self.assertRaisesRegex(DataError, "Observation clock disagrees"):
            feed.candles("EUR/USD", H1, NOW + 31_000)
        for bad in (-1, float(NOW), None, True):
            with self.subTest(now=bad), self.assertRaisesRegex(DataError, "Invalid observation time"):
                feed.candles("EUR/USD", H1, bad)
        with self.assertRaisesRegex(DataError, "Unsupported FOREX/stock candle interval"):
            feed.candles("EUR/USD", 2 * H1, NOW)
        with self.assertRaisesRegex(DataError, "choose FOREX or Stock"):
            feed.candles("BTC/USD", H1, NOW)

    def test_history_filters_the_served_bars(self):
        feed, _ = self.forex()
        rows = feed.history("EUR/USD", H1, GRID - 5 * H1, GRID)
        self.assertEqual([b.t for b in rows], [GRID - (5 - i) * H1 for i in range(5)])

    def test_close_releases_the_session(self):
        feed, session = self.forex()
        feed.candles("EUR/USD", H1, NOW)
        feed.close()
        self.assertTrue(session.closed)


class YahooQuoteTests(unittest.TestCase):
    def feed(self, traded_ms):
        return provider({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="CURRENCY"),
                         ("EURUSD=X", "1m"): chart("EURUSD=X", [GRID - M1], kind="CURRENCY",
                                                   price=1.0842, traded_ms=traded_ms),
                         ("AAPL", "1d"): meta_only("AAPL"),
                         ("AAPL", "1m"): chart("AAPL", price=187.5, traded_ms=GRID - 20 * H1)},
                        {**EURUSD, **AAPL})

    def test_quote_shape_survives_fresh_quote(self):
        feed, session = self.feed(NOW - 4000)
        quotes = feed.quotes(["EUR/USD", "AAPL/USD"])
        self.assertEqual(set(quotes), {"EUR/USD", "AAPL/USD"})
        quote = quotes["EUR/USD"]
        self.assertEqual((quote["bid"], quote["ask"], quote["last"]), (1.0842, 1.0842, 1.0842))
        self.assertEqual((quote["asof_ms"], quote["symbol"], quote["quote_kind"]), (NOW, "EUR/USD", "last_price"))
        self.assertEqual((quote["synthetic"], quote["executable"], quote["spread_observed"]), (False, False, False))
        self.assertEqual((quote["market_state"], quote["last_trade_ms"]), ("open", (NOW - 4000) // 1000 * 1000))
        self.assertEqual(quotes["AAPL/USD"]["market_state"], "closed")
        for pair, price in (("EUR/USD", 1.0842), ("AAPL/USD", 187.5)):
            fresh = fresh_quote(quotes[pair], NOW)
            self.assertIsNotNone(fresh)
            self.assertEqual((fresh["bid"], fresh["ask"], fresh["executable"], fresh["symbol"]),
                             (price, price, False, pair))
        self.assertIsNone(fresh_quote(quote, NOW + 31_000))
        self.assertEqual(session.calls[-1][:3], ("AAPL", "1m", "1d"))

    def test_quiet_market_reads_closed_and_bad_prices_fail(self):
        feed, session = self.feed(NOW - 1_800_001)
        self.assertEqual(feed.quotes(["EUR/USD"])["EUR/USD"]["market_state"], "closed")
        session.table[("EURUSD=X", "1m")] = chart("EURUSD=X", kind="CURRENCY", price=None)
        with self.assertRaises(DataError):
            feed.quotes(["EUR/USD"])
        session.table[("EURUSD=X", "1m")] = chart("EURUSD=X", kind="CURRENCY", price=0)
        with self.assertRaises(DataError):
            feed.quotes(["EUR/USD"])
        with self.assertRaisesRegex(DataError, "choose FOREX or Stock"):
            feed.quotes(["BTC/USD"])

    def test_slow_quote_request_is_stale(self):
        ticks = iter([0.0, 0.0, 6.0])  # instrument lookup, quote start, quote end
        session = FakeSession({("EURUSD=X", "1d"): meta_only("EURUSD=X", kind="CURRENCY"),
                               ("EURUSD=X", "1m"): chart("EURUSD=X", kind="CURRENCY", traded_ms=NOW)})
        feed = YahooMarketData(session, monotonic=lambda: next(ticks), wall_clock=lambda: NOW / 1000)
        feed.set_classes(EURUSD)
        with self.assertRaisesRegex(DataError, "quote request is stale"):
            feed.quotes(["EUR/USD"])


# ---------------------------------------------------------------- market_feed
class CryptoFeed:
    def __init__(self, venue, pairs):
        self.venue, self.pairs, self.calls = venue, set(pairs), []

    def supports_pair(self, pair):
        return pair in self.pairs

    def validate_pair(self, pair):
        self.calls.append(("validate", pair))
        if pair not in self.pairs:
            raise DataError("unsupported pair")
        return pair

    def available_pairs(self):
        return sorted(self.pairs)

    def candles(self, pair, interval, now):
        self.calls.append(("candles", pair))
        return [(self.venue, pair, interval)]

    def source_metadata(self, pair, interval, now=None):
        return {"venue": self.venue, "pair": pair}

    def quotes(self, pairs):
        self.calls.append(("quotes", tuple(pairs)))
        return {pair: {"symbol": pair, "source": self.venue, "asof_ms": NOW - 5} for pair in pairs}

    def reset_candle_cache(self):
        self.calls.append(("reset",))

    def close(self):
        self.calls.append(("close",))


class SessionFeed(CryptoFeed):
    def __init__(self):
        super().__init__("Sessions", ["EUR/USD", "AAPL/USD"])
        self.classes, self.clocks = None, {}

    def set_classes(self, classes):
        self.classes = dict(classes)

    def validate_pair(self, pair, asset_class=None):
        self.calls.append(("validate", pair, asset_class))
        if pair not in self.pairs:
            raise DataError("unsupported pair")
        return pair

    def clock(self, pair):
        return self.clocks.setdefault(pair, SessionClock())


ASSETS = {"BTC": {"symbol": "BTC/USDC", "price_decimals": 2},
          "XRP": {"symbol": "XRP/USDC", "price_decimals": 4, "asset_class": "crypto"},
          "EUR": {"symbol": "EUR/USD", "price_decimals": 5, "asset_class": "forex"},
          "AAPL": {"symbol": "aapl/usd", "price_decimals": 2, "asset_class": "stock"}}


class AssetRoutingTests(unittest.TestCase):
    def setUp(self):
        self.deribit = CryptoFeed("Deribit", ["BTC/USDC"])
        self.binance = CryptoFeed("Binance", ["BTC/USDC", "XRP/USDC", "EUR/USD"])
        self.sessions = SessionFeed()
        self.feed = DashboardMarketData(deribit=self.deribit, binance=self.binance, sessions=self.sessions,
                                        wall_clock=lambda: NOW / 1000)
        self.feed.set_assets(ASSETS)

    def test_set_assets_records_only_non_crypto_pairs(self):
        expected = {"EUR/USD": "forex", "AAPL/USD": "stock"}
        self.assertEqual(self.feed.asset_classes, expected)
        self.assertEqual(self.sessions.classes, expected)
        self.assertEqual(self.feed.asset_class("eur-usd"), "forex")
        self.assertEqual(self.feed.asset_class("BTC/USDC"), "crypto")
        self.assertEqual(self.feed.asset_class("DOGE/USDT"), "crypto")
        self.feed.set_assets({"BTC": ASSETS["BTC"]})
        self.assertEqual((self.feed.asset_classes, self.sessions.classes), ({}, {}))
        with self.assertRaises(DataError):
            self.feed.set_assets({"X": {"symbol": "X/USD", "asset_class": "bond"}})

    def test_forex_and_stock_candles_come_from_the_sessions_provider(self):
        self.assertEqual(self.feed.candles("EUR/USD", H1, NOW), [("Sessions", "EUR/USD", H1)])
        self.assertEqual(self.feed.chart_candles("AAPL/USD", H4, NOW), [("Sessions", "AAPL/USD", H4)])
        meta = self.feed.source_metadata("EUR/USD", H1)
        self.assertEqual((meta["venue"], meta["preference"]), ("Sessions", "deribit_first"))
        # Binance lists EUR/USD too, yet a FOREX-classed pair never reaches a crypto venue.
        self.assertEqual(self.deribit.calls + self.binance.calls, [])
        self.feed.set_preference("binance")
        self.assertEqual(self.feed.candles("EUR/USD", H1, NOW)[0][0], "Sessions")
        self.assertEqual(self.binance.calls, [])

    def test_crypto_routing_is_untouched(self):
        self.assertEqual(self.feed.candles("BTC/USDC", H4, NOW)[0][0], "Deribit")
        self.assertEqual(self.feed.candles("XRP/USDC", H4, NOW)[0][0], "Binance")
        self.assertEqual(self.feed.validate_pair("BTC/USDC"), "BTC/USDC")
        self.assertEqual(self.feed.validate_pair("BTC/USDC", "binance"), "BTC/USDC")
        self.assertEqual(self.feed.validate_pair("XRP/USDC", asset_class="crypto"), "XRP/USDC")
        with self.assertRaises(DataError):
            self.feed.validate_pair("DOGE/USDT")
        self.assertEqual(self.sessions.calls, [])
        self.assertEqual(self.feed.available_pairs(), ["BTC/USDC", "EUR/USD", "XRP/USDC"])

    def test_crypto_only_feed_never_creates_the_sessions_provider(self):
        feed = DashboardMarketData(deribit=self.deribit, binance=self.binance, wall_clock=lambda: NOW / 1000)
        feed.set_assets({"BTC": ASSETS["BTC"]})
        feed.candles("BTC/USDC", H4, NOW)
        feed.quotes(["BTC/USDC"])
        feed.validate_pair("BTC/USDC")
        self.assertIs(feed.clock("BTC/USDC"), CONTINUOUS)
        feed.reset_candle_cache()
        feed.close()
        self.assertIsNone(feed._sessions)

    def test_quotes_are_grouped_per_provider(self):
        quotes = self.feed.quotes(["BTC/USDC", "EUR/USD", "XRP/USDC", "AAPL/USD"])
        self.assertEqual({pair: quote["source"] for pair, quote in quotes.items()},
                         {"BTC/USDC": "Deribit", "EUR/USD": "Sessions", "XRP/USDC": "Binance",
                          "AAPL/USD": "Sessions"})
        self.assertEqual(self.sessions.calls, [("quotes", ("EUR/USD", "AAPL/USD"))])
        self.assertEqual((quotes["EUR/USD"]["asof_ms"], quotes["EUR/USD"]["provider_observed_ms"]), (NOW, NOW - 5))

    def test_clock_per_asset_class(self):
        self.assertIs(self.feed.clock("BTC/USDC"), CONTINUOUS)
        self.assertIs(self.feed.clock("UNKNOWN/USDT"), CONTINUOUS)
        clock = self.feed.clock("EUR/USD")
        self.assertIsInstance(clock, SessionClock)
        self.assertIs(self.feed.clock("EUR/USD"), clock)
        self.assertIsNot(self.feed.clock("AAPL/USD"), clock)

    def test_validate_pair_with_an_explicit_asset_class(self):
        # Settings validation runs before set_assets, so the class is passed in.
        feed = DashboardMarketData(deribit=self.deribit, binance=self.binance, sessions=self.sessions)
        self.assertEqual(feed.validate_pair("AAPL/USD", asset_class="stock"), "AAPL/USD")
        self.assertEqual(feed.validate_pair("EUR/USD", preference="binance", asset_class="forex"), "EUR/USD")
        self.assertEqual(self.sessions.calls, [("validate", "AAPL/USD", "stock"), ("validate", "EUR/USD", "forex")])
        with self.assertRaisesRegex(DataError, "unsupported"):
            feed.validate_pair("TSLA/USD", asset_class="stock")
        with self.assertRaisesRegex(DataError, "Asset class must be"):
            feed.validate_pair("AAPL/USD", asset_class="bond")
        self.assertEqual(self.deribit.calls + self.binance.calls, [])
        self.assertEqual(feed.asset_classes, {})

    def test_validate_pair_uses_the_recorded_class_by_default(self):
        self.assertEqual(self.feed.validate_pair("EUR/USD"), "EUR/USD")
        self.assertEqual(self.sessions.calls, [("validate", "EUR/USD", "forex")])
        self.assertEqual(self.binance.calls, [])

    def test_reset_and_close_reach_the_sessions_provider(self):
        self.feed.reset_candle_cache()
        self.feed.close()
        self.assertEqual(self.sessions.calls, [("reset",), ("close",)])

    def test_real_yahoo_provider_behind_the_dashboard_feed(self):
        starts = [GRID - (80 - i) * H1 for i in range(80)]
        session = FakeSession({("EURUSD=X", "1d"): chart("EURUSD=X", kind="CURRENCY"),
                               ("EURUSD=X", "60m"): chart("EURUSD=X", starts, kind="CURRENCY")})
        yahoo = YahooMarketData(session, monotonic=lambda: 1.0, wall_clock=lambda: NOW / 1000)
        feed = DashboardMarketData(deribit=self.deribit, binance=self.binance, sessions=yahoo,
                                   wall_clock=lambda: NOW / 1000)
        self.assertEqual(feed.validate_pair("EUR/USD", asset_class="forex"), "EUR/USD")
        feed.set_assets(ASSETS)
        bars = feed.candles("EUR/USD", H1, NOW)
        self.assertEqual(bars[-1].end, GRID - 1)
        with use_clock(feed.clock("EUR/USD")):
            validate_candles(bars, H1, NOW, minimum=30)
        self.assertEqual(feed.source_metadata("EUR/USD", H1)["venue"], "Yahoo Finance")


# ---------------------------------------------------------------- settings
def asset(name, symbol, kind=None, enabled=True, decimals=3):
    entry = {"name": name, "symbol": symbol, "enabled": enabled, "price_decimals": decimals}
    if kind is not None:
        entry["asset_class"] = kind
    return entry


class AssetClassSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "settings.json"

    def load(self, assets):
        self.path.write_text(json.dumps({"assets": assets}), encoding="utf-8")
        return load_settings(self.path)[0]

    def test_asset_class_is_kept_for_non_crypto_and_omitted_for_crypto(self):
        assets = self.load([asset("BTC", "BTC/USDC"), asset("ETH", "ETH/USDC", "crypto"),
                            asset("EUR", "EUR/USD", "forex", decimals=5), asset("AAPL", "AAPL/USD", "stock"),
                            asset("GBP", "GBP/USD", "forex", enabled=False)])
        self.assertEqual(assets, {
            "BTC": {"symbol": "BTC/USDC", "price_decimals": 3},
            "ETH": {"symbol": "ETH/USDC", "price_decimals": 3},
            "EUR": {"symbol": "EUR/USD", "price_decimals": 5, "asset_class": "forex"},
            "AAPL": {"symbol": "AAPL/USD", "price_decimals": 3, "asset_class": "stock"}})
        self.assertEqual([classes.asset_class(cfg) for cfg in assets.values()],
                         ["crypto", "crypto", "forex", "stock"])

    def test_unknown_asset_class_is_rejected(self):
        for kind in ("bond", "FOREX", "", 1, ["forex"], True):
            with self.subTest(kind=kind), self.assertRaisesRegex(DataError, "Asset class must be"):
                self.load([asset("EUR", "EUR/USD", kind)])

    def test_settings_editor_accepts_the_optional_key(self):
        document = {"assets": [asset("BTC", "BTC/USDC"), asset("ETH", "ETH/USDC", "crypto"),
                               asset("EUR", "EUR/USD", "forex", decimals=5),
                               asset("AAPL", "AAPL/USD", "stock", decimals=2)],
                    "strategy": {}, "refresh_seconds": 15}
        assets, rules, refresh = validate_document(document, self.root)
        self.assertEqual(assets["EUR"], {"symbol": "EUR/USD", "price_decimals": 5, "asset_class": "forex"})
        self.assertEqual(assets["AAPL"]["asset_class"], "stock")
        self.assertNotIn("asset_class", assets["BTC"])
        self.assertNotIn("asset_class", assets["ETH"])
        self.assertEqual(refresh, 15)
        self.assertEqual(list(self.root.iterdir()), [])  # the check leaves no file behind

    def test_settings_editor_rejects_bad_classes_and_other_extra_keys(self):
        base = {"strategy": {}, "refresh_seconds": 15}
        with self.assertRaisesRegex(DataError, "Asset class must be"):
            validate_document({**base, "assets": [asset("EUR", "EUR/USD", "bond")]}, self.root)
        with self.assertRaisesRegex(DataError, "Asset class must be"):
            validate_document({**base, "assets": [asset("EUR", "EUR/USD", "forex", enabled=False) | {"asset_class": 3},
                                                  asset("BTC", "BTC/USDC")]}, self.root)
        with self.assertRaisesRegex(DataError, "needs name, symbol"):
            validate_document({**base, "assets": [asset("EUR", "EUR/USD", "forex") | {"venue": "x"}]}, self.root)


# ---------------------------------------------------------------- asset_class
class AssetClassRulesTests(unittest.TestCase):
    def test_validate_and_lookup(self):
        self.assertEqual(classes.ASSET_CLASSES, ("crypto", "forex", "stock"))
        self.assertEqual(classes.validate_asset_class(None), "crypto")
        self.assertEqual(classes.asset_class(None), "crypto")
        self.assertEqual(classes.asset_class({}), "crypto")
        self.assertEqual(classes.asset_class({"asset_class": "stock"}), "stock")
        for bad in ("Forex", "equity", 0, False, ("forex",)):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                classes.validate_asset_class(bad)
        self.assertEqual(set(classes.LABELS), set(classes.ASSET_CLASSES))

    def test_only_crypto_uses_the_network_and_gex(self):
        for cfg, expected in [({}, True), ({"asset_class": "crypto"}, True), (None, True),
                              ({"asset_class": "forex"}, False), ({"asset_class": "stock"}, False)]:
            with self.subTest(cfg=cfg):
                self.assertIs(classes.uses_nn(cfg), expected)
                self.assertIs(classes.uses_gex(cfg), expected)
        with self.assertRaises(DataError):
            classes.uses_nn({"asset_class": "bond"})

    def test_rules_for_crypto_returns_the_same_object(self):
        rules = Rules()
        self.assertIs(classes.rules_for(rules, {"symbol": "BTC/USDC"}), rules)
        self.assertIs(classes.rules_for(rules, {"asset_class": "crypto"}), rules)

    def test_rules_for_forex_disables_gex_targets_and_volume_scoring(self):
        rules = replace(Rules(), smc_gex_targets=True, perky_score_volume=True)
        seen = classes.rules_for(rules, {"asset_class": "forex"})
        self.assertEqual((seen.smc_gex_targets, seen.perky_score_volume), (False, False))
        self.assertEqual(replace(seen, smc_gex_targets=True, perky_score_volume=True, fee_rate=rules.fee_rate,
                                 slippage_rate=rules.slippage_rate,
                                 smc_min_exit_distance_pct=rules.smc_min_exit_distance_pct), rules)
        self.assertEqual((seen.fee_rate, seen.slippage_rate), (rules.forex_fee_rate, rules.forex_slippage_rate))
        self.assertEqual((rules.smc_gex_targets, rules.perky_score_volume), (True, True))

    def test_rules_for_stock_disables_gex_targets_only(self):
        rules = replace(Rules(), smc_gex_targets=True, perky_score_volume=True)
        seen = classes.rules_for(rules, {"asset_class": "stock"})
        self.assertEqual((seen.smc_gex_targets, seen.perky_score_volume), (False, True))
        self.assertEqual(replace(seen, smc_gex_targets=True, fee_rate=rules.fee_rate, slippage_rate=rules.slippage_rate,
                                 smc_min_exit_distance_pct=rules.smc_min_exit_distance_pct), rules)
        self.assertEqual((seen.fee_rate, seen.slippage_rate), (rules.stock_fee_rate, rules.stock_slippage_rate))
        quiet = replace(rules, perky_score_volume=False)
        self.assertFalse(classes.rules_for(quiet, {"asset_class": "stock"}).perky_score_volume)

    def test_not_applicable_reading_carries_no_signal(self):
        reading = classes.not_applicable_reading(NOW)
        self.assertIsNone(reading["signal"])
        self.assertIsNone(reading["error"])
        self.assertEqual((reading["applicable"], reading["status"], reading["expires_ms"]),
                         (False, "NOT_APPLICABLE", NOW))
        self.assertIn("cryptocurrency only", reading["note"])


if __name__ == "__main__":
    unittest.main()
