"""Tests for the causal multi-timeframe EMA-bias helper."""
import unittest

from adaptive_crypto.core import Candle
from adaptive_crypto.pine_mtf import (
    DASHBOARD_INTERVALS,
    _derive_daily,
    build_bias_series,
)


M15 = 900_000
H1 = 3_600_000
H4 = 14_400_000
D1 = 86_400_000

BASE = (1_800_000_000_000 // D1) * D1


def make_candles(interval, closes, start=BASE):
    bars = []
    t = start
    for c in closes:
        o = float(c)
        h = o + 1.0
        l = o - 1.0
        bars.append(Candle(t, o, h, l, float(c), 1000.0, interval))
        t += interval
    return bars


def local_ema(values, length):
    alpha = 2.0 / (length + 1)
    out = []
    value = None
    for item in values:
        if value is None:
            value = float(item)
        else:
            value = alpha * item + (1.0 - alpha) * value
        out.append(value)
    return out


def local_bias(closes):
    fast = local_ema(closes, 20)
    slow = local_ema(closes, 50)
    return [1 if f > s else -1 if f < s else 0 for f, s in zip(fast, slow)]


def chart(interval, count, start=BASE):
    return make_candles(interval, [100.0] * count, start=start)


class BiasSeriesTests(unittest.TestCase):
    def test_empty_chart_returns_empty(self):
        self.assertEqual(build_bias_series([], {}), [])

    def test_increasing_decreasing_constant_bias(self):
        closes = [100.0 + i for i in range(60)]
        feed = make_candles(H1, closes)
        bars = chart(H1, len(closes))
        result = build_bias_series(bars, {H1: feed})
        self.assertEqual(result[-1][H1], 1)

        closes = [160.0 - i for i in range(60)]
        feed = make_candles(H1, closes)
        result = build_bias_series(bars, {H1: feed})
        self.assertEqual(result[-1][H1], -1)

        closes = [100.0] * 60
        feed = make_candles(H1, closes)
        result = build_bias_series(bars, {H1: feed})
        self.assertEqual(result[-1][H1], 0)

    def test_native_15m_opposite_direction_to_1h(self):
        # 8 hour chart window.
        m15 = make_candles(M15, [100.0 - i * 0.1 for i in range(32)])
        h1 = make_candles(H1, [100.0 + i for i in range(8)])
        bars = chart(H1, 8)
        result = build_bias_series(bars, {M15: m15, H1: h1})
        self.assertEqual(result[-1][M15], -1)
        self.assertEqual(result[-1][H1], 1)

    def test_all_four_frames_present_with_daily_from_h4(self):
        days = 3
        bars = chart(H1, days * 24)
        m15 = make_candles(M15, [100.0 + i * 0.05 for i in range(days * 96)])
        h1 = make_candles(H1, [100.0 + i * 0.2 for i in range(days * 24)])
        h4 = make_candles(H4, [100.0 + i * 0.8 for i in range(days * 6)])
        result = build_bias_series(bars, {M15: m15, H1: h1, H4: h4})
        self.assertEqual(set(result[-1]), set(DASHBOARD_INTERVALS))
        self.assertEqual(result[-1][D1], 1)

    def test_prefix_invariance_when_future_appended(self):
        closes = [100.0 + i * 0.1 for i in range(96)]
        m15 = make_candles(M15, closes)
        h1 = make_candles(H1, [100.0 + i * 0.4 for i in range(24)])
        base_result = build_bias_series(chart(H1, 12), {M15: m15[:48], H1: h1[:12]})
        extended_result = build_bias_series(chart(H1, 24), {M15: m15, H1: h1})
        self.assertEqual(extended_result[:12], base_result)

    def test_lower_tf_selection_uses_last_completed_bar(self):
        # Four 15m bars per hour; the bias at an hour close reflects the final
        # 15m bar of that hour, not a future or earlier bar.
        m15 = make_candles(M15, [100.0 + i * 0.1 for i in range(8)])
        bars = chart(H1, 2)
        result = build_bias_series(bars, {M15: m15})
        expected = local_bias([b.c for b in m15])
        self.assertEqual(result[0][M15], expected[3])
        self.assertEqual(result[1][M15], expected[7])

    def test_stale_frame_is_not_forward_filled(self):
        bars = chart(H1, 3)
        feed = make_candles(H1, [100.0 + i for i in range(2)])  # only two hours
        result = build_bias_series(bars, {H1: feed})
        self.assertIn(H1, result[1])
        self.assertNotIn(H1, result[2])

    def test_gapped_frame_unavailable_past_gap(self):
        bars = chart(H1, 4)
        closes = [100.0 + i for i in range(4)]
        feed = make_candles(H1, closes)
        # Remove the third hour entirely, then append a future hour.
        gapped = [feed[0], feed[1], feed[3]]
        result = build_bias_series(bars, {H1: gapped})
        self.assertIn(H1, result[0])
        self.assertIn(H1, result[1])
        self.assertNotIn(H1, result[2])
        self.assertNotIn(H1, result[3])

    def test_future_context_bar_ignored(self):
        # The last 4h candle ends beyond the chart window; it must not be used.
        bars = chart(H1, 8)
        h4 = make_candles(H4, [100.0 + i for i in range(3)])
        result = build_bias_series(bars, {H4: h4})
        # Only the two completed 4h bars within the window are eligible.
        self.assertIn(H4, result[-1])
        self.assertEqual(result[-1][H4], local_bias([100.0, 101.0])[-1])

    def test_invalid_frame_omitted_others_survive(self):
        bars = chart(H1, 8)
        m15 = make_candles(M15, [100.0 + i * 0.1 for i in range(32)])
        bad = make_candles(H1, [100.0] * 8)
        bad[3] = Candle(bad[3].t, 100.0, 90.0, 110.0, 100.0, 1000.0, H1)  # h < l
        result = build_bias_series(bars, {M15: m15, H1: bad})
        self.assertIn(M15, result[-1])
        self.assertNotIn(H1, result[-1])

    def test_malformed_timestamp_or_interval_is_isolated(self):
        bars = chart(H1, 8)
        m15 = make_candles(M15, [100.0 + i * 0.1 for i in range(32)])
        base_h1 = make_candles(H1, [100.0] * 8)

        bad_t = list(base_h1)
        bad_t[3] = Candle("bad", 100.0, 101.0, 99.0, 100.0, 1000.0, H1)
        result = build_bias_series(bars, {M15: m15, H1: bad_t})
        self.assertIn(M15, result[-1])
        self.assertNotIn(H1, result[-1])
        self.assertIn(H1, result[2])

        bad_interval = list(base_h1)
        bad_interval[3] = Candle(
            bad_interval[3].t, 100.0, 101.0, 99.0, 100.0, 1000.0, "3600000"
        )
        result = build_bias_series(bars, {M15: m15, H1: bad_interval})
        self.assertIn(M15, result[-1])
        self.assertNotIn(H1, result[-1])
        self.assertIn(H1, result[2])

    def test_wrong_interval_and_duplicate_omitted(self):
        bars = chart(H1, 4)
        wrong = make_candles(M15, [100.0] * 8)
        result = build_bias_series(bars, {H1: wrong})
        self.assertNotIn(H1, result[-1])

        dup = make_candles(H1, [100.0, 101.0, 102.0])
        dup.append(Candle(dup[-1].t, 103.0, 104.0, 102.0, 103.0, 1000.0, H1))
        result = build_bias_series(bars, {H1: dup})
        self.assertNotIn(H1, result[-1])

    def test_daily_rejects_trailing_partial_day(self):
        h4 = make_candles(H4, [100.0] * 9)
        daily, _ = _derive_daily(h4, h4[-1].end)
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0].t, BASE)

    def test_daily_rejects_misaligned_leading_group(self):
        h4 = make_candles(H4, [100.0] * 6, start=BASE + H4)
        daily, _ = _derive_daily(h4, h4[-1].end)
        self.assertEqual(daily, [])

    def test_daily_held_within_day_and_updated_at_close(self):
        # Two complete days: day 0 rises, day 1 falls. The daily bias holds the
        # last completed day between closes and flips once day 1 completes.
        h4_closes = [100.0 + i for i in range(6)] + [104.0 - i for i in range(6)]
        h4 = make_candles(H4, h4_closes)
        bars = chart(H1, 48)
        result = build_bias_series(bars, {H4: h4})
        self.assertIn(D1, result[23])
        self.assertEqual(result[23][D1], 0)
        self.assertEqual(result[24][D1], 0)
        self.assertEqual(result[47][D1], -1)

    def test_daily_gap_does_not_pretend_continuous_ema(self):
        # Day 0 and day 2 complete, day 1 partial (last bar dropped creates a
        # gap, so only day 0 is within the valid contiguous H4 prefix).
        h4 = make_candles(H4, [100.0] * (6 * 3))
        h4 = [h4[i] for i in range(len(h4)) if i != 11]
        daily, day_numbers = _derive_daily(h4, h4[-1].end)
        self.assertEqual(len(daily), 1)
        self.assertEqual(day_numbers, [BASE // D1])

    def test_input_immutability(self):
        closes = [100.0 + i * 0.1 for i in range(32)]
        m15 = make_candles(M15, closes)
        h1 = make_candles(H1, [100.0 + i for i in range(8)])
        bars = chart(H1, 8)
        feeds = {M15: m15, H1: h1}
        m15_before = list(m15)
        h1_before = list(h1)
        bars_before = list(bars)
        build_bias_series(bars, feeds)
        self.assertEqual(m15, m15_before)
        self.assertEqual(h1, h1_before)
        self.assertEqual(bars, bars_before)
        self.assertEqual(set(feeds), {M15, H1})


if __name__ == "__main__":
    unittest.main()
