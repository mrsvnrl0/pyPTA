"""Paper trades for FOREX/stock assets: Perky SMC decides alone, Parente is never asked."""
from dataclasses import replace
import copy
from pathlib import Path
import tempfile
import unittest

from adaptive_crypto.asset_class import rules_for
from adaptive_crypto.core import Candle, DataError, H4, M5, Rules
from adaptive_crypto.neural_engine import NeuralEngine
from adaptive_crypto.neural_ledger import NeuralStore, validate
from adaptive_crypto.smc_paper import evaluate_smc_only

ASSETS = {"EUR": {"symbol": "EUR/USD", "price_decimals": 5, "asset_class": "forex"}}
NOW = (1800000000000//H4)*H4+1000
RULES = Rules(strategy_model="neural_network", fee_rate=.004, smc_min_exit_distance_pct=3.,
              paper_floor=0, risk_per_trade=.02, max_total_risk=.05)


def bars(now=NOW, count=120, low=None):
    boundary = now//M5*M5
    rows = [Candle(boundary-(count-i)*M5, 100., 101., 99., 100., 0., M5) for i in range(count)]
    if low is not None:
        last = rows[-1]
        rows[-1] = Candle(last.t, last.o, last.h, low, last.c, last.v, M5)
    return rows


def quote(now=NOW, price=100.):
    return {"bid": price, "ask": price, "last": price, "asof_ms": now, "executable": False}


def market(now=NOW, identity="pine:fx", *, tp1=101., tp2=102.):
    plan = {"id": identity, "key": identity, "setup_key": "block:1", "source": "pine_smc",
            "side": "long", "stop": 99.5, "target": tp1, "tp1": tp1, "tp2": tp2,
            "exit_price": tp2 or tp1, "signal_end": now//M5*M5-1, "interval_ms": 3600000,
            "expires_ms": now+30000, "checks": [{"status": "pass", "key": "pine_rejection"}]}
    return {"source": "pine_smc", "guide": {"status": "qualified", "expires_ms": now+30000},
            "suggestion": plan, "suggestions": [plan]}


class RefusingParente:
    identity = "a"*64
    trained_through_ms = 0

    def predict(self, candles, asset):
        raise AssertionError("Parente must never run for a non-crypto asset")


class SmcOnlyPaperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = NeuralStore(Path(self.temp.name)/"paper.neural.json", ASSETS, RULES)
        self.engine = NeuralEngine(ASSETS, RULES, self.store, model=RefusingParente())
        self.rules = rules_for(RULES, ASSETS["EUR"])

    def evaluate(self, now=NOW, price=100., smc=None, **kwargs):
        return evaluate_smc_only(self.engine, "EUR", kwargs.get("quote", quote(now, price)),
                                 kwargs.get("low", bars(now)), now, kwargs.get("errors"),
                                 smc_market=smc, rules=kwargs.get("rules", self.rules),
                                 market_state=kwargs.get("market_state", "open"))

    def trades(self):
        return self.store.snapshot()["assets"]["EUR"]["trades"]

    def test_class_rules_replace_crypto_costs_and_exit_distance(self):
        self.assertEqual((self.rules.fee_rate, self.rules.slippage_rate, self.rules.smc_min_exit_distance_pct),
                         (RULES.forex_fee_rate, RULES.forex_slippage_rate, RULES.forex_min_exit_distance_pct))
        self.assertEqual(RULES.fee_rate, .004)

    def test_qualified_plan_opens_without_any_model_fields(self):
        row = self.evaluate(smc=market())
        trade = self.trades()[0]
        self.assertEqual(trade["entry_origin"], "smc_only")
        self.assertEqual((trade["label"], trade["model_id"], trade["probabilities"]), ("SMC", None, {}))
        self.assertEqual((trade["stop"], trade["tp1"], trade["target"]), (99.5, 101., 102.))
        self.assertAlmostEqual(trade["entry"], 100.*(1+RULES.forex_slippage_rate))
        self.assertEqual(trade["fee_rate"], RULES.forex_fee_rate)
        self.assertEqual(row["neural"]["active_count"], 1)
        self.assertIn("SMC PAPER BUY", self.store.snapshot()["outbox"][0]["text"])
        self.assertNotIn("Parente 5/2", self.store.snapshot()["outbox"][0]["text"])
        validate(self.store.snapshot())

    def test_no_plan_closed_market_or_stale_history_cannot_open(self):
        self.evaluate()
        self.evaluate(smc=market(), market_state="closed")
        self.evaluate(smc=market(), low=[])
        self.assertEqual(self.trades(), [])

    def test_crypto_scaled_rules_would_block_the_same_plan(self):
        self.evaluate(smc=market(), rules=RULES)
        self.assertEqual(self.trades(), [])

    def test_same_setup_cannot_reopen(self):
        self.evaluate(smc=market())
        self.evaluate(now=NOW+2000, smc=market(NOW+2000))
        self.assertEqual(len(self.trades()), 1)

    def test_completed_bar_through_stop_closes_at_stop(self):
        self.evaluate(smc=market())
        later = NOW+2*M5  # the first bar that starts after the entry
        self.evaluate(now=later, low=bars(later, low=99.4))
        trade = self.trades()[0]
        self.assertEqual((trade["status"], trade["exit_reason"]), ("stopped", "stop"))
        self.assertLess(trade["realized_pnl"], 0)
        self.assertIn("SMC PAPER SELL", self.store.snapshot()["outbox"][-1]["text"])
        validate(self.store.snapshot())

    def test_live_price_at_target_closes_and_closed_market_price_does_not(self):
        self.evaluate(smc=market())
        self.evaluate(now=NOW+2000, price=102.5, market_state="closed")
        self.assertEqual(self.trades()[0]["status"], "active")
        self.evaluate(now=NOW+3000, price=102.5)
        trade = self.trades()[0]
        self.assertEqual((trade["status"], trade["exit_reason"]), ("sold", "target"))
        self.assertGreater(trade["realized_pnl"], 0)
        validate(self.store.snapshot())

    def test_choch_exit_only_when_that_strategy_is_selected(self):
        self.evaluate(smc=market())
        reversal = {"pine_structure": {"alerts": {"Exit Long": True}}}
        self.evaluate(now=NOW+2000, smc=reversal)
        self.assertEqual(self.trades()[0]["status"], "active")
        self.evaluate(now=NOW+3000, smc=reversal, rules=replace(self.rules, paper_exit_mode="choch_bos"))
        self.assertEqual(self.trades()[0]["exit_reason"], "choch_bos")
        validate(self.store.snapshot())

    def test_ledger_rejects_model_fields_on_an_smc_only_trade(self):
        self.evaluate(smc=market())
        original = self.store.snapshot()
        for mutate in (lambda t: t.update(model_id="a"*64),
                       lambda t: t.update(probabilities={"BUY": 1., "HOLD": 0., "SELL": 0.}),
                       lambda t: t.update(label="BUY"),
                       lambda t: t["smc_entry_plan"].update(stop=90.)):
            corrupted = copy.deepcopy(original)
            mutate(corrupted["assets"]["EUR"]["trades"][0])
            with self.assertRaises(DataError):
                validate(corrupted)


if __name__ == "__main__":
    unittest.main()
