"""Causal dashboard rules layered on the Pine indicator; no network or ledger."""
import copy
from dataclasses import replace
import unittest

from adaptive_crypto.core import Candle, Rules, passed
from adaptive_crypto.neural_engine import NeuralEngine
from adaptive_crypto.pine_guidance import RULE_LABEL, analyse_pine_market, pine_confluence, pine_suggested_stop


class PineGuidanceTests(unittest.TestCase):
    # Retired 2026-11-10: these tests exercised the pre-Perky rejection/order-block
    # plan model that the Perky SMC V5 port replaced (see docs/perky_smc_port.md).
    # - completed_rejection_bracket_and_explicit_dashboard_provenance -> test_qualified_perky_plan_uses_signal_bracket
    # - earlier_failed_quality_does_not_disqualify_later_valid_plan -> test_unqualified_perky_candidates_report_their_blocker
    # - earlier_failed_rejection_does_not_disqualify_later_valid_plan -> no rejection gate; Perky signals qualify entries
    # - same_bar_block_creation_cannot_count_as_prior_rejection -> no rejection gate; Perky signals qualify entries
    # - live_score_decay_below_threshold_blocks_entry -> test_unqualified_perky_candidates_report_their_blocker
    # - mitigated_block_and_neutral_regime_never_offer_entry -> Perky Filtered gates (perky_gates blocker)
    # - quote_cannot_reenter_block_or_cross_target -> test_quote_outside_perky_bracket_blocks_entry
    # - rejection_wick_that_breached_stop_is_not_a_new_valid_plan -> test_quote_outside_perky_bracket_blocks_entry
    # - gex_outage_keeps_tp1_and_marks_tp2_pending -> test_gex_state_never_changes_perky_targets
    # - tp2_requires_farther_liquidity_and_eligible_regime -> GEX no longer selects plan TP2 (test_gex_state_never_changes_perky_targets)
    # - structure_grade_threshold_uses_confirmed_break -> no break-strength gate; Perky Filtered gates (test_unqualified_perky_candidates_report_their_blocker)
    def setUp(self):
        self.interval = 300000
        self.now = 8 * self.interval + 1000
        self.bars = [Candle(i * self.interval, 104, 106, 103, 104, 1, self.interval) for i in range(8)]
        self.bars[-1] = Candle(7 * self.interval, 101, 105, 99, 104, 2, self.interval)
        self.quote = {"bid": 104, "ask": 104.02, "asof_ms": self.now}
        self.rules = replace(Rules(), smc_gex_targets=True)
        self.structure = {
            "source": "pine_smc", "status": "ready", "regime": "bullish",
            "asof_ms": self.bars[-1].end, "interval_ms": self.interval,
            "last_bar_ms": self.bars[-1].t, "last_closed_ms": self.bars[-1].end,
            "settings": {"min_strength": "Weak", "min_ob_score": 0},
            "events": [{"kind": "BOS", "side": "long", "known_ms": self.bars[5].end, "strength": 3}],
            "zones": [{"id": "block-1", "side": "long", "low": 98, "high": 102,
                       "created_ms": self.bars[2].t, "known_ms": self.bars[4].end,
                       "status": "tested", "touches": 1, "score": 2.4, "initial_score": 3}],
            "liquidity": [{"price": p, "side": side, "bar_ms": self.bars[1].t,
                           "known_ms": self.bars[3].end, "taken": False}
                          for p, side in [(110, "long"), (120, "long"), (90, "short")]]}
        self.profile = {"status": "ready", "coverage_complete": True, "base": "BTC", "price_currency":"USD", "exposure_currency":"USD", "spot": 104.01, "stale": False,
                        "asof_ms": self.now - 1000, "calculated_ms": self.now,
                        "expires_ms": self.now + 3600000, "regime": "positive",
                        "call_wall": {"strike": 120}, "put_wall": {"strike": 90}}

    def use_perky(self, side="long", targets=(110, 115, 120), stop=None, kind="SWEEP",
                  qualifies=True, score=6, cooldown_allowed=True, minimum_score=5):
        """Attach a Perky SMC V5 snapshot for the latest completed bar, as run_perky_strategy emits."""
        bar = self.bars[-1]
        long = side == "long"
        if stop is None:
            stop = 98 * .9999 if long else 112 * 1.0001
        signal = {"kind": kind, "side": side, "level": None, "signal_price": bar.l if long else bar.h,
                  "signal_ms": bar.t, "signal_end": bar.end, "known_ms": bar.end,
                  "score": score, "minimum_score": minimum_score,
                  "score_parts": {"sweep": 2, "choch": 1, "fvg": 1, "ob": 1, "ema": 1},
                  "htf_agreement": 0, "qualifies": qualifies, "cooldown_allowed": cooldown_allowed}
        if qualifies:
            signal.update(stop=stop, targets=list(targets))
        self.structure["perky"] = {"status": "ready", "interval_ms": self.interval,
                                   "last_closed_ms": bar.end, "last_bar_ms": bar.t, "asof_ms": bar.end,
                                   "settings": {"stop_mode": "Structure", "cooldown_bars": 25},
                                   "signal": copy.deepcopy(signal), "signals": [copy.deepcopy(signal)],
                                   "qualified_signals": [copy.deepcopy(signal)] if qualifies else []}
        return signal

    def run_market(self, **overrides):
        arguments = dict(structure=self.structure, bars=self.bars, quote=self.quote,
                         rules=self.rules, now=self.now, symbol="BTC/USD", profile=self.profile)
        arguments.update(overrides)
        return analyse_pine_market(**arguments)

    def codes(self, result):
        return {b["code"] for b in result["guide"]["blockers"]}

    def test_qualified_perky_plan_uses_signal_bracket(self):
        self.use_perky()
        result = self.run_market()
        self.assertIsNone(result["error"])
        self.assertEqual(result["guide"]["status"], "qualified")
        plan = result["suggestion"]
        self.assertEqual(plan["source"], "pine_smc")
        self.assertEqual(plan["rule"], RULE_LABEL)
        self.assertEqual(plan["entry_price"], 104.02)
        self.assertEqual(plan["signal_entry_price"], 99)
        self.assertAlmostEqual(plan["stop"], 98 * .9999)
        self.assertEqual((plan["tp1"], plan["tp2"], plan["tp3"], plan["exit_price"]), (110, 115, 120, 120))
        self.assertEqual(plan["target_sweep_buffer_bps"], 0)
        self.assertLess(plan["stop"], plan["entry_price"])
        self.assertLess(plan["entry_price"], plan["tp1"])
        self.assertLess(plan["tp1"], plan["tp2"])
        self.assertLess(plan["tp2"], plan["tp3"])
        self.assertTrue(passed(plan["checks"]))
        accepted = NeuralEngine._qualified_plan(result, self.quote, self.now)
        self.assertEqual(accepted["key"], plan["key"])

    def test_unqualified_perky_candidates_report_their_blocker(self):
        cases = [(dict(qualifies=False, score=4), "perky_score_below_minimum"),
                 (dict(qualifies=False, cooldown_allowed=False), "perky_cooldown"),
                 (dict(qualifies=False), "perky_gates")]
        for arguments, code in cases:
            with self.subTest(code=code):
                self.use_perky(**arguments)
                result = self.run_market()
                self.assertIsNone(result["suggestion"])
                self.assertIn(code, self.codes(result))
        self.use_perky()
        self.structure["perky"].update(signals=[], qualified_signals=[])
        self.assertIn("perky_signal_missing", self.codes(self.run_market()))

    def test_identity_is_stable_across_quote_updates_and_inputs_unchanged(self):
        self.use_perky()
        original = copy.deepcopy(self.structure)
        first = self.run_market()["suggestion"]
        later = self.run_market(now=self.now + 100, quote={**self.quote, "asof_ms": self.now + 100,
                                                        "bid": 104.01, "ask": 104.03})["suggestion"]
        self.assertEqual(first["key"], later["key"])
        self.assertNotEqual(first["entry_price"], later["entry_price"])
        self.assertEqual(self.structure, original)

    def test_missing_gap_stale_future_and_preconfirmation_data_fail_closed(self):
        cases = [
            {"quote": None}, {"quote": {**self.quote, "asof_ms": self.now - 30000}},
            {"quote": {**self.quote, "asof_ms": self.now + 1}},
            {"quote": {**self.quote, "asof_ms": self.bars[-1].end}},
            {"bars": self.bars[:3] + self.bars[4:]},
            {"structure": {**self.structure, "last_closed_ms": self.bars[-2].end}},
            {"structure": {**self.structure, "asof_ms": self.now + 1}}]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                result = self.run_market(**arguments)
                self.assertIsNone(result["suggestion"])
                self.assertEqual(result["guide"]["status"], "unavailable")
                self.assertEqual(result["gex_context"]["liquidity_choices"], [])

    def test_confirmation_slot_boundary_expires_old_structure(self):
        result = self.run_market(now=9 * self.interval + 1,
                                 quote={**self.quote, "asof_ms": 9 * self.interval + 1})
        self.assertIsNone(result["suggestion"])
        self.assertEqual(result["guide"]["status"], "unavailable")

    def test_quote_outside_perky_bracket_blocks_entry(self):
        self.use_perky()
        for bid, ask in ((120, 120.02), (97.5, 97.52)):
            with self.subTest(ask=ask):
                result = self.run_market(quote={**self.quote, "bid": bid, "ask": ask})
                self.assertIsNone(result["suggestion"])
                self.assertIn("perky_bracket_invalid", self.codes(result))

    def test_unconfirmed_and_spent_liquidity_is_not_used(self):
        self.use_perky()
        self.structure["liquidity"][0]["known_ms"] = self.now + 1
        result = self.run_market()
        self.assertEqual([p["price"] for p in result["gex_context"]["liquidity_choices"] if p["side"] == "long"], [120])
        self.assertEqual(result["liquidity"]["nearest_above"]["price"], 120)
        self.bars[6] = Candle(6 * self.interval, 104, 121, 103, 104, 2, self.interval)
        result = self.run_market()
        self.assertFalse(any(p["side"] == "long" for p in result["gex_context"]["liquidity_choices"]))
        self.assertIsNone(result["liquidity"]["nearest_above"])

    def test_spread_limit_is_preserved(self):
        self.use_perky()
        result = self.run_market(quote={**self.quote, "ask": 106})
        self.assertIsNone(result["suggestion"])
        self.assertIn("spread_too_wide", self.codes(result))

    def test_gex_state_never_changes_perky_targets(self):
        self.use_perky()
        cases = [(self.profile, True), ({**self.profile, "regime": "negative"}, True), (None, False),
                 ({**self.profile, "status": "partial"}, False),
                 ({**self.profile, "asof_ms": self.now - 300000}, False),
                 ({**self.profile, "expires_ms": self.now}, False),
                 ({**self.profile, "base": "ETH"}, False), ({**self.profile, "spot": 130}, False)]
        for profile, ready in cases:
            with self.subTest(profile=profile):
                result = self.run_market(profile=profile)
                plan = result["suggestion"]
                self.assertEqual((plan["tp1"], plan["tp2"], plan["tp3"], plan["exit_price"]), (110, 115, 120, 120))
                self.assertEqual(plan["tp2_reason"], "Perky SMC V5 structural target 2")
                self.assertTrue(result["gex_context"]["liquidity_choices"])
                self.assertEqual(result["gex_context"]["ready"], ready)

    def test_position_stop_uses_only_current_matching_unbreached_pine_block(self):
        self.structure["zones"][0].update(kind="OB", status="active")
        position = {"side": "long", "stop_price": 70}
        value = pine_suggested_stop(position, self.structure, self.quote, self.rules, self.now)
        self.assertAlmostEqual(value, 98 * .9999)
        self.assertEqual(position["stop_price"], 70)
        self.assertIsNone(pine_suggested_stop({"side": "short"}, self.structure, self.quote, self.rules, self.now))
        self.assertIsNone(pine_suggested_stop(position, self.structure, None, self.rules, self.now))
        self.structure["zones"][0]["status"] = "mitigated"
        self.assertIsNone(pine_suggested_stop(position, self.structure, self.quote, self.rules, self.now))

    def test_confluence_retains_pine_source_and_does_not_leak_future_liquidity(self):
        self.structure["liquidity"][0]["known_ms"] = self.now + 1000
        value = pine_confluence(self.structure, self.quote, self.rules, self.profile, self.now, "BTC/USD")
        self.assertEqual(value["source"], "pine_smc")
        self.assertEqual(value["pine_structure"], self.structure)
        self.assertEqual(value["selected_ms"], self.now)
        self.assertFalse(any(p["price"] == 110 for p in value["liquidity_choices"]))
        stale = pine_confluence(self.structure, None, self.rules, self.profile, self.now, "BTC/USD")
        self.assertEqual(stale["liquidity_choices"], [])
        self.assertFalse(stale["ready"])

    def test_short_bracket_only_proposed_when_margin_mode_enabled(self):
        self.bars = [Candle(b.t, 210-b.o, 210-b.l, 210-b.h, 210-b.c, b.v, b.interval) for b in self.bars]
        self.structure["regime"] = "bearish"
        self.structure["events"][0]["side"] = "short"
        self.structure["zones"][0].update(side="short", low=108, high=112)
        self.structure["liquidity"] = [
            {**p, "side": "short" if p["side"] == "long" else "long", "price": 210-p["price"]}
            for p in self.structure["liquidity"]]
        self.use_perky(side="short", targets=(100, 95, 90))
        quote = {"bid": 105.98, "ask": 106, "asof_ms": self.now}
        profile = {**self.profile, "spot": 105.99, "call_wall": {"strike": 120}, "put_wall": {"strike": 90}}
        spot = self.run_market(quote=quote, profile=profile)
        self.assertIsNone(spot["suggestion"])
        self.assertIn("spot_short_context_only", self.codes(spot))
        result = self.run_market(quote=quote, profile=profile, rules=replace(self.rules, market_mode="margin"))
        plan = result["suggestion"]
        self.assertEqual(plan["side"], "short")
        self.assertGreater(plan["stop"], plan["entry_price"])
        self.assertGreater(plan["entry_price"], plan["tp1"])
        self.assertGreater(plan["tp1"], plan["tp2"])
        self.assertGreater(plan["tp2"], plan["tp3"])


if __name__ == "__main__":
    unittest.main()
