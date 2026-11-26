"""Parente conviction gates and 4H boundary confirmations."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from adaptive_crypto.core import H4, M5
from adaptive_crypto.neural_engine import NeuralEngine
from adaptive_crypto.neural_ledger import NeuralStore, validate
from adaptive_crypto.state_paths import open_stores
from tests.currency_fixtures import fx
from tests.neural_fixtures import ASSETS, NOW, RULES, FakeModel, bars, qualified_market, quote


class WeakBuyModel(FakeModel):
    """The 2026-11-17 SOL case: a BUY that leads HOLD by under five points."""

    def predict(self, candles, asset):
        signal = super().predict(candles, asset)
        signal["probabilities"] = {"BUY": .5060, "HOLD": .4572, "SELL": .0368}
        return signal


def boundary_market(now, signal_end):
    """A qualified long whose confirming bar closed exactly on the 4H boundary."""
    market = qualified_market(now)
    market["suggestion"]["signal_end"] = signal_end
    market["suggestions"] = [market["suggestion"]]
    return market


class NeuralBoundaryGraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.case_number = 0

    def fresh_state(self, rules=RULES, model=None):
        self.case_number += 1
        self.rules = rules
        self.path = Path(self.temp.name) / (str(self.case_number) + ".neural.json")
        self.store = NeuralStore(self.path, ASSETS, rules)
        self.model = model or FakeModel("BUY")
        self.engine = NeuralEngine(ASSETS, rules, self.store, model=self.model)

    def evaluate(self, now=NOW, *, label=None, smc=None, price=100.):
        if label is not None:
            self.model.label = label
        return self.engine.evaluate("BTC", quote(now, price), bars(now),
                                    bars(now, interval=M5), now,
                                    smc_market=smc, fx_quote=fx(now))

    def snapshot(self):
        return self.store.snapshot()

    def test_weak_buy_is_not_actionable_and_is_logged(self):
        self.fresh_state(model=WeakBuyModel("BUY"))
        row = self.evaluate(smc=qualified_market())
        self.assertEqual(self.snapshot()["assets"]["BTC"]["trades"], [])
        self.assertFalse(row["neural"]["conviction"]["ok"])
        self.assertIn("conviction margin", row["neural"]["result"])
        decisions = self.snapshot()["decisions"]
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["label"], "BUY")
        self.assertFalse(decisions[0]["executed"])
        validate(self.snapshot())

    def test_confident_buy_still_opens(self):
        self.fresh_state()
        self.evaluate(smc=qualified_market())
        self.assertEqual(len(self.snapshot()["assets"]["BTC"]["trades"]), 1)
        self.assertTrue(self.snapshot()["decisions"][0]["executed"])

    def test_boundary_plan_uses_the_expiring_buy_within_grace(self):
        self.fresh_state()
        self.evaluate()
        later = NOW + H4
        boundary = (later // H4) * H4 - 1
        row = self.evaluate(later + 10_000, label="HOLD",
                            smc=boundary_market(later + 10_000, boundary))
        record = self.snapshot()["assets"]["BTC"]
        self.assertEqual(len(record["trades"]), 1)
        self.assertEqual(record["trades"][0]["signal_end"], boundary - H4)
        self.assertIn("boundary grace", record["last_result"])
        self.assertEqual(row["neural"]["confirmation"]["source"], "boundary_grace")
        self.assertEqual(row["neural"]["confirmation"]["age_ms"], later + 10_000 - (boundary + 1))
        self.assertTrue(any(decision["parente_source"] == "boundary_grace" and decision["executed"]
                            for decision in self.snapshot()["decisions"]))
        validate(self.snapshot())

    def test_grace_window_is_configurable_and_disabled_at_zero(self):
        self.fresh_state(replace(RULES, nn_boundary_grace_seconds=0))
        self.evaluate()
        later = NOW + H4
        boundary = (later // H4) * H4 - 1
        row = self.evaluate(later + 10_000, label="HOLD",
                            smc=boundary_market(later + 10_000, boundary))
        self.assertEqual(self.snapshot()["assets"]["BTC"]["trades"], [])
        self.assertEqual(row["neural"]["result"],
                         "Parente HOLD; waiting for SMC entry and Parente BUY confirmation")
        self.assertIsNone(row["neural"].get("confirmation"))

    def test_a_new_sell_boundary_never_reopens_an_expiring_buy(self):
        self.fresh_state()
        self.evaluate()
        later = NOW + H4
        boundary = (later // H4) * H4 - 1
        row = self.evaluate(later + 10_000, label="SELL",
                            smc=boundary_market(later + 10_000, boundary))
        self.assertEqual(self.snapshot()["assets"]["BTC"]["trades"], [])
        self.assertIn("SELL", row["neural"]["result"])
        self.assertIsNone(row["neural"].get("confirmation"))

    def test_unchanged_decisions_are_not_appended_twice(self):
        self.fresh_state()
        self.evaluate()
        self.evaluate(NOW + 1000)
        self.assertEqual(len(self.snapshot()["decisions"]), 1)
        self.evaluate(NOW + 2000, smc=qualified_market(NOW + 2000))
        decisions = self.snapshot()["decisions"]
        self.assertEqual(len(decisions), 2)
        self.assertTrue(decisions[-1]["executed"])
        validate(self.snapshot())

    def test_decisions_survive_the_sqlite_projection(self):
        base = Path(self.temp.name) / "sqlite.json"
        with open_stores(base, ASSETS, RULES, "sqlite") as (paper, _):
            engine = NeuralEngine(ASSETS, RULES, paper, model=FakeModel("BUY"))
            engine.evaluate("BTC", quote(NOW), bars(NOW), bars(NOW, interval=M5), NOW,
                            smc_market=qualified_market(), fx_quote=fx(NOW))
            self.assertEqual(len(paper.snapshot()["decisions"]), 1)
        with open_stores(base, ASSETS, RULES, "sqlite") as (paper, _):
            decisions = paper.snapshot()["decisions"]
            self.assertEqual(len(decisions), 1)
            self.assertTrue(decisions[0]["executed"])
            validate(paper.snapshot())


if __name__ == "__main__":
    unittest.main()
