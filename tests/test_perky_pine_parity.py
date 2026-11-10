"""Source-derived parity tests for the Perky SMC Python port.

These cover the confirmed executable mismatches against the published Pine
script without changing upstream Pine: exit booleans computed before entry
flips, capped/pre-update FVG+OB targets, four-timeframe full alignment, and
momentum remaining an informational marker with no automatic paper bracket.
"""
import unittest
from unittest.mock import patch

from adaptive_crypto.core import Candle, H4, M5, Rules
from adaptive_crypto.neural_engine import NeuralEngine
from adaptive_crypto.perky_smc import _PerkyEngine, run_perky_strategy, settings_from_rules
from dataclasses import replace


NOW = (1_800_000_000_000 // H4) * H4 + 1000


def candles(count=60, interval=H4):
    end = NOW // interval * interval
    bars = []
    for i in range(count):
        o = 100.0 + (i % 5) - 2
        c = 100.0 + ((i + 1) % 5) - 2
        bars.append(Candle(end - (count - i) * interval, o, max(o, c) + 1, min(o, c) - 1, c, 1000.0, interval))
    return bars


def engine(rules=None):
    return _PerkyEngine(candles(), settings_from_rules(rules if rules is not None else Rules()))


class ExitPreFlipTests(unittest.TestCase):
    def test_opposite_choch_emits_old_position_exit(self):
        eng = engine()
        eng.in_long, eng.in_short = True, False
        eng.last_bull_choch, eng.last_bear_choch = False, True
        eng._update_exit_state(len(eng.bars) - 1, [{"kind": "CHoCH", "side": "short", "structure": "internal"}])
        self.assertTrue(eng._exit_long)
        self.assertFalse(eng.in_long)
        self.assertTrue(eng.in_short)


class TargetCapTests(unittest.TestCase):
    def test_fvg_and_ob_targets_are_capped(self):
        eng = engine()
        index = len(eng.bars) - 1
        bar = eng.bars[index]
        atr = eng.atr[index]
        self.assertIsNotNone(atr)
        eng.fvgs = [{"bias": 1, "top": bar.c + 30, "bottom": bar.c + 20, "known_ms": 1}]
        eng.order_blocks = [{"bias": -1, "low": bar.c + 20, "high": bar.c + 21, "known_ms": 1}]
        self.assertEqual(eng._nearest_fvg_target(1, index, atr), bar.c + atr)
        self.assertEqual(eng._nearest_ob_target(1, index, atr), bar.c + atr * 1.5)


class FullAlignmentTests(unittest.TestCase):
    def test_full_alignment_requires_all_four_timeframes(self):
        eng = engine()
        eng.htf_bias[-1] = {900_000: 1, 3_600_000: 1, 14_400_000: 1}
        self.assertFalse(eng._alert_flags()["\u2726 Full Bullish Alignment"])
        eng.htf_bias[-1] = {900_000: 1, 3_600_000: 1, 14_400_000: 1, 86_400_000: 1}
        self.assertTrue(eng._alert_flags()["\u2726 Full Bullish Alignment"])


class MomentumGuardTests(unittest.TestCase):
    def test_qualified_plan_rejects_momentum_signal_kind(self):
        from adaptive_crypto.core import DataError
        plan = {"source": "pine_smc", "side": "long", "id": "p", "key": "p",
                "signal_kind": "MOMENTUM", "signal_end": NOW - 1000,
                "expires_ms": NOW + 30000, "checks": [{"status": "pass"}],
                "stop": 90.0, "tp1": 105.0, "target": 110.0, "exit_price": 110.0}
        market = {"source": "pine_smc", "guide": {"status": "qualified", "expires_ms": NOW + 30000},
                  "suggestion": plan, "suggestions": [plan]}
        quote = {"bid": 99.0, "ask": 100.0, "asof_ms": NOW}
        with self.assertRaises(DataError):
            NeuralEngine._qualified_plan(market, quote, NOW)


class MomentumFeedTests(unittest.TestCase):
    def momentum_bars(self, count=24, interval=M5):
        end = NOW // interval * interval
        bars = []
        for i in range(count):
            if i == count - 1:
                o, c = 101.0, 102.0
            elif i >= count - 3:
                o, c = 102.0, 101.0
            else:
                o, c = 100.0, 100.5
            bars.append(Candle(end - (count - i) * interval, o, max(o, c) + 0.5, min(o, c) - 0.5, c, 1000.0, interval))
        return bars

    def test_momentum_has_no_bracket_and_updates_shared_only(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        result = run_perky_strategy(self.momentum_bars(), NOW, rules)
        signals = [s for s in result.get("qualified_signals", [])]
        self.assertTrue(any(s["kind"] == "MOMENTUM" and s["side"] == "long" for s in signals), signals)
        for s in signals:
            if s["kind"] == "MOMENTUM":
                self.assertNotIn("stop", s)
                self.assertNotIn("targets", s)

    def test_momentum_updates_shared_cooldown_only_when_gated(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=True, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        eng = _PerkyEngine(self.momentum_bars(), settings_from_rules(rules))
        for i in range(len(eng.bars)):
            eng.feed(i)
        last = len(eng.bars) - 1
        self.assertTrue(any(s["kind"] == "MOMENTUM" for s in eng._last_fired), eng._last_fired)
        self.assertEqual(eng.last_entry, last)
        self.assertEqual(eng.last_long_entry, -10 ** 9)
        self.assertEqual(eng.last_short_entry, -10 ** 9)

    def test_momentum_ignores_fvg_ob_and_bias_gates(self):
        # Momentum never applies require_fvg/require_ob/require_smc_bias.
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=True, perky_require_fvg=True, perky_require_ob=True,
                        perky_require_choch=True, perky_cooldown_bars=5)
        result = run_perky_strategy(self.momentum_bars(), NOW, rules)
        kinds = [s["kind"] for s in result.get("qualified_signals", [])]
        self.assertIn("MOMENTUM", kinds)

    def test_failed_raw_sweep_does_not_shadow_momentum(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=True, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        bars = self.momentum_bars()
        eng = _PerkyEngine(bars, settings_from_rules(rules))
        last = len(bars) - 1
        for i in range(last):
            eng.feed(i)
        bar = bars[last]
        # Inject a sweep-low that the final bar wicks below and closes above:
        # it is "present" but its prior-bias gate fails, so momentum must emit.
        eng.sweep_lows.insert(0, {"price": (bar.l + bar.c) / 2, "bar": last - 3,
                                  "bar_ms": bars[last - 3].t, "known_ms": bar.end,
                                  "known_index": last - 1, "broken": False,
                                  "wick_seen": False, "mitigated": False})
        eng.feed(last)
        kinds = [s["kind"] for s in eng._last_fired]
        self.assertIn("MOMENTUM", kinds)
        self.assertNotIn("SWEEP", kinds)

    def test_momentum_always_honors_ema_and_rsi(self):
        base = dict(smc_setup_minutes=5, perky_min_score=0, perky_gate_all=False,
                    perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                    perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                    perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                    perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                    perky_require_choch=False, perky_cooldown_bars=5)
        for field, value in (("perky_ema_filter", True), ("perky_rsi_filter", True)):
            with self.subTest(field=field):
                rules = replace(Rules(), **base, **{field: True})
                eng = _PerkyEngine(self.momentum_bars(), settings_from_rules(rules))
                last = len(eng.bars) - 1
                for i in range(last):
                    eng.feed(i)
                if field == "perky_ema_filter":
                    eng.ema_fast[last] = eng.bars[last].c + 100.0
                else:
                    eng.rsi[last] = 75.0
                eng.feed(last)
                self.assertNotIn("MOMENTUM", [s["kind"] for s in eng._last_fired])

    def test_momentum_keeps_pine_guidance_informational(self):
        from adaptive_crypto.pine_guidance import analyse_pine_market
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        bars = self.momentum_bars()
        structure = run_perky_strategy(bars, NOW, rules)
        quote = {"bid": 100.0, "ask": 100.2, "asof_ms": NOW}
        market = analyse_pine_market(structure, bars, quote, rules, NOW, "BTC/USDC")
        self.assertIsNone(market["error"])
        self.assertIsNone(market["suggestion"])

    def test_unqualified_choch_suppresses_momentum(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        bars = self.momentum_bars()
        eng = _PerkyEngine(bars, settings_from_rules(rules))
        last = len(bars) - 1
        for i in range(last):
            eng.feed(i)

        def fake_breaks(index, state, internal):
            if internal:
                return [{"kind": "CHoCH", "side": "long", "structure": "internal",
                         "level": 101.5, "pivot_ms": bars[last - 1].t,
                         "time_ms": bars[last].t, "known_ms": bars[last].end, "strength": None}]
            return []

        with patch.object(eng, "_detect_structure_breaks", side_effect=fake_breaks):
            eng.feed(last)
        kinds = [s["kind"] for s in eng._last_fired]
        self.assertNotIn("MOMENTUM", kinds)

    def test_momentum_does_not_erase_opposite_sweep(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0,
                        perky_gate_all=False, perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=False, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        bars = self.momentum_bars()
        eng = _PerkyEngine(bars, settings_from_rules(rules))
        last = len(bars) - 1
        for i in range(last):
            eng.feed(i)
        bar = bars[last]
        # A bear sweep wicks above a pivot and closes back below it, coexisting
        # with the bullish momentum on the same bar.
        eng.sweep_highs.insert(0, {"price": (bar.c + bar.h) / 2, "bar": last - 3,
                                   "bar_ms": bars[last - 3].t, "known_ms": bar.end,
                                   "known_index": last - 1, "broken": False,
                                   "wick_seen": False, "mitigated": False})
        eng.feed(last)
        kinds = {(s["side"], s["kind"]) for s in eng._last_fired}
        self.assertIn(("long", "MOMENTUM"), kinds)
        self.assertIn(("short", "SWEEP"), kinds)


class PriorStateSweepTests(unittest.TestCase):
    def prior_bars(self):
        interval = M5
        end = NOW // interval * interval
        bars = []
        for i in range(24):
            if i == 23:
                bars.append(Candle(end - interval, 101.0, 102.6, 100.0, 102.0, 1000.0, interval))
            elif i >= 21:
                bars.append(Candle(end - (24 - i) * interval, 102.0, 102.5, 101.0, 101.0, 1000.0, interval))
            else:
                bars.append(Candle(end - (24 - i) * interval, 100.0, 100.5, 99.5, 100.3, 1000.0, interval))
        return bars

    def test_sweep_uses_prior_filter_but_post_score(self):
        rules = replace(Rules(), smc_setup_minutes=5, perky_min_score=0, perky_gate_all=False,
                        perky_ema_filter=False, perky_rsi_filter=False,
                        perky_score_sweep=True, perky_score_choch=True, perky_score_fvg=True,
                        perky_score_ob=True, perky_score_ema=True, perky_score_rsi=True,
                        perky_score_htf=True, perky_score_volume=True, perky_score_killzone=False,
                        perky_require_smc_bias=False, perky_require_fvg=True, perky_require_ob=False,
                        perky_require_choch=False, perky_cooldown_bars=5)
        bars = self.prior_bars()
        eng = _PerkyEngine(bars, settings_from_rules(rules))
        last = len(bars) - 1
        for i in range(last):
            eng.feed(i)
        bar = bars[last]
        # Close sits inside this bullish FVG, but the bar's low invalidates it.
        eng.fvgs.insert(0, {"bias": 1, "top": 103.0, "bottom": 101.0, "known_ms": bar.end})
        eng.sweep_lows.insert(0, {"price": 101.5, "bar": last - 3, "bar_ms": bars[last - 3].t,
                                  "known_ms": bar.end, "known_index": last - 1, "broken": False,
                                  "wick_seen": False, "mitigated": False})
        eng.feed(last)
        sweeps = [s for s in eng._last_fired if s["kind"] == "SWEEP" and s["side"] == "long"]
        self.assertTrue(sweeps, eng._last_fired)
        self.assertFalse(sweeps[0]["score_features"]["fvg_in_direction"])


class TargetPreCaptureTests(unittest.TestCase):
    def test_pre_capture_survives_zone_invalidation_long_and_short(self):
        eng = engine()
        index = len(eng.bars) - 1
        bar = eng.bars[index]
        atr = eng.atr[index]
        eng.fvgs = [
            {"bias": 1, "top": bar.c + 1.5 * atr, "bottom": bar.c + 0.5 * atr, "known_ms": 1},
            {"bias": -1, "top": bar.c - 0.5 * atr, "bottom": bar.c - 1.5 * atr, "known_ms": 1},
        ]
        eng.order_blocks = [
            {"bias": -1, "low": bar.c + 0.8 * atr, "high": bar.c + 0.9 * atr, "known_ms": 1},
            {"bias": 1, "low": bar.c - 0.9 * atr, "high": bar.c - 0.8 * atr, "known_ms": 1},
        ]
        # Pre-capture reads the zones before the current bar deletes them.
        self.assertAlmostEqual(eng._nearest_fvg_target(1, index, atr), bar.c + 0.5 * atr)
        self.assertAlmostEqual(eng._nearest_ob_target(1, index, atr), bar.c + 0.8 * atr)
        self.assertAlmostEqual(eng._nearest_fvg_target(-1, index, atr), bar.c - 0.5 * atr)
        self.assertAlmostEqual(eng._nearest_ob_target(-1, index, atr), bar.c - 0.8 * atr)
        # The same bar's wicks then invalidate the FVGs (a bullish low wicks
        # below its bottom, a bearish high wicks above its top) and the bearish
        # long-target order block is crossed by the bar's high.
        eng._delete_invalid_fvgs(index)
        eng._update_order_blocks(index)
        self.assertEqual(eng.fvgs, [])
        self.assertFalse(any(block["bias"] == -1 for block in eng.order_blocks))


if __name__ == "__main__":
    unittest.main()
