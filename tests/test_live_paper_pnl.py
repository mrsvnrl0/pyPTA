"""Live unrealized P/L for open paper trades without touching the ledger."""
import copy
import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from adaptive_crypto.core import DataError, H4, Rules
from adaptive_crypto.neural_engine import NeuralEngine
from adaptive_crypto.neural_ledger import (NeuralStore, close_trade, normalize_manual_order,
                                           open_manual_trade, validate)
from adaptive_crypto.trade_records import paper_records
from tests.currency_fixtures import fx
from tests.neural_fixtures import ASSETS, NOW, RULES, FakeModel, bars, quote


BASE_RULES = replace(RULES, nn_limitations=False, paper_equity=10000.,
                     fee_rate=.005, slippage_rate=.002)


def fake_runtime(document, market=None, data=None, assets=ASSETS, rules=BASE_RULES):
    return SimpleNamespace(
        positions=SimpleNamespace(snapshot=lambda: {}),
        store=SimpleNamespace(snapshot=lambda: copy.deepcopy(document)),
        market=market or {},
        data=data or {},
        assets=assets,
        rules=rules,
    )


def expected_estimate(trade, mark, sell_rate):
    fill = mark * (1 - trade["slippage_rate"])
    proceeds = fill * trade["quantity"] * sell_rate
    exit_fee = fill * trade["quantity"] * trade["fee_rate"] * sell_rate
    return proceeds - trade["collateral"] - trade["entry_fee"] - exit_fee


class LivePaperPnlEstimationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "paper.json"

    def open_trade(self, store, engine, *, manual_price=100., budget=1000., rules=BASE_RULES):
        reading = engine.read("BTC", bars(NOW), NOW)["signal"]
        order = normalize_manual_order("a" * 32, "amount", budget, manual_price=manual_price)
        store.transaction(lambda d: open_manual_trade(
            d, "BTC", reading, quote(NOW, manual_price), rules, NOW, order, fx=fx(NOW)))
        return store.snapshot()["assets"]["BTC"]["trades"][-1]

    def market(self, bid=100., ask=None, now=NOW, symbol="BTC/USDC", *, conversion=None,
               quote_symbol=None, error=None):
        if ask is None:
            ask = bid + 0.01
        q = {"bid": bid, "ask": ask, "asof_ms": now}
        if quote_symbol is not None:
            q["symbol"] = quote_symbol
        row = {"symbol": symbol, "quote": q, "error": error,
               "account_conversion": fx(now) if conversion is None else conversion}
        return {"BTC": row}

    def test_fresh_bid_changes_unrealized_pnl_with_mark(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        trade = self.open_trade(store, engine, manual_price=100.)
        with patch("time.time", return_value=NOW / 1000.0):
            low = paper_records(fake_runtime(store.snapshot(), self.market(bid=90.)))["active"][0]
            high = paper_records(fake_runtime(store.snapshot(), self.market(bid=110.)))["active"][0]
        self.assertEqual(low["mark_price"], 90.)
        self.assertEqual(high["mark_price"], 110.)
        self.assertAlmostEqual(low["estimated_net_usd"], expected_estimate(trade, 90., 1.0))
        self.assertAlmostEqual(high["estimated_net_usd"], expected_estimate(trade, 110., 1.0))
        self.assertLess(low["estimated_net_usd"], 0.)
        self.assertGreater(high["estimated_net_usd"], 0.)
        self.assertLess(low["estimated_net_usd"], high["estimated_net_usd"])

    def test_estimate_matches_close_trade_on_isolated_copy_and_ledger_unchanged(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        trade = self.open_trade(store, engine, manual_price=100.)
        original = store.snapshot()
        current_fx = fx(NOW)
        with patch("time.time", return_value=NOW / 1000.0):
            estimate = paper_records(fake_runtime(original, self.market(bid=105.)))["active"][0]["estimated_net_usd"]
        cloned = copy.deepcopy(original)
        cloned_trade = next(t for t in cloned["assets"]["BTC"]["trades"] if t["id"] == trade["id"])
        close_trade(cloned, cloned_trade, 105., NOW, "target", fx=current_fx)
        self.assertAlmostEqual(estimate, cloned_trade["realized_pnl"])
        self.assertAlmostEqual(estimate, expected_estimate(trade, 105., 1.0))
        self.assertEqual(store.snapshot(), original)
        validate(store.snapshot())

    def test_recorded_fees_and_slippage_survive_global_settings_change(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        self.open_trade(store, engine, manual_price=100.)
        changed_rules = replace(BASE_RULES, fee_rate=.01, slippage_rate=.003)
        reopened = NeuralStore(self.path, ASSETS, changed_rules)
        trade = reopened.snapshot()["assets"]["BTC"]["trades"][-1]
        with patch("time.time", return_value=NOW / 1000.0):
            estimate = paper_records(fake_runtime(
                reopened.snapshot(), self.market(bid=105.), rules=changed_rules))["active"][0]["estimated_net_usd"]
        self.assertAlmostEqual(estimate, expected_estimate(trade, 105., 1.0))
        self.assertEqual((trade["fee_rate"], trade["slippage_rate"]), (.005, .002))

    def test_non_usd_pair_price_up_but_usd_loss_and_fx_change(self):
        assets = {"ETH": {"symbol": "ETH/BTC", "price_decimals": 8}}
        path = Path(self.temp.name) / "eth.json"
        store = NeuralStore(path, assets, BASE_RULES)
        engine = NeuralEngine(assets, BASE_RULES, store, model=FakeModel())
        reading = engine.read("ETH", bars(NOW), NOW)["signal"]
        order = normalize_manual_order("b" * 32, "amount", 1000., manual_price=.03)
        entry_fx = fx(NOW, "BTC", 80000., 79900.)
        store.transaction(lambda d: open_manual_trade(
            d, "ETH", reading, quote(NOW, .03), BASE_RULES, NOW, order, fx=entry_fx))
        trade = store.snapshot()["assets"]["ETH"]["trades"][-1]

        def eth_market(sell):
            conversion = fx(NOW, "BTC", sell + 100., sell)
            row = {"symbol": "ETH/BTC", "quote": {"bid": .033, "ask": .0331, "asof_ms": NOW},
                   "account_conversion": conversion}
            return {"ETH": row}

        with patch("time.time", return_value=NOW / 1000.0):
            cheap = paper_records(fake_runtime(store.snapshot(), eth_market(70000.),
                                               assets=assets))["active"][0]["estimated_net_usd"]
            dear = paper_records(fake_runtime(store.snapshot(), eth_market(90000.),
                                              assets=assets))["active"][0]["estimated_net_usd"]
        self.assertLess(cheap, 0.)
        self.assertGreater(dear, 0.)
        self.assertAlmostEqual(cheap, expected_estimate(trade, .033, 70000.))
        self.assertAlmostEqual(dear, expected_estimate(trade, .033, 90000.))

    def test_usd_identity_path_uses_unit_conversion(self):
        assets = {"BTC": {"symbol": "BTC/USD", "price_decimals": 2}}
        path = Path(self.temp.name) / "usd.json"
        store = NeuralStore(path, assets, BASE_RULES)
        engine = NeuralEngine(assets, BASE_RULES, store, model=FakeModel())
        reading = engine.read("BTC", bars(NOW), NOW)["signal"]
        order = normalize_manual_order("c" * 32, "amount", 1000., manual_price=100.)
        store.transaction(lambda d: open_manual_trade(
            d, "BTC", reading, quote(NOW, 100.), BASE_RULES, NOW, order, fx=fx(NOW, "USD")))
        trade = store.snapshot()["assets"]["BTC"]["trades"][-1]
        row = {"symbol": "BTC/USD", "quote": {"bid": 105., "ask": 105.01, "asof_ms": NOW},
               "account_conversion": None}
        with patch("time.time", return_value=NOW / 1000.0):
            estimate = paper_records(fake_runtime(store.snapshot(), {"BTC": row},
                                                  assets=assets))["active"][0]["estimated_net_usd"]
        self.assertAlmostEqual(estimate, expected_estimate(trade, 105., 1.0))

    def test_missing_stale_future_fx_and_stale_mismatched_quote_are_unavailable(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        self.open_trade(store, engine, manual_price=100.)

        cases = []
        cases.append(("no-fx", {"BTC": {"symbol": "BTC/USDC", "quote": {"bid": 105., "ask": 105.01, "asof_ms": NOW}}}))
        cases.append(("stale-fx", self.market(conversion=fx(NOW - 30000))))
        cases.append(("future-fx", self.market(conversion=fx(NOW + 50000))))
        cases.append(("stale-quote", self.market(bid=105., now=NOW - 40000)))
        cases.append(("mismatch-symbol", self.market(quote_symbol="ETH/USDC")))
        cases.append(("market-symbol", {"BTC": {"symbol": "ETH/USDC", "quote": {"bid": 105., "ask": 105.01, "asof_ms": NOW}, "account_conversion": fx(NOW)}}))
        for name, market in cases:
            with self.subTest(name=name), patch("time.time", return_value=NOW / 1000.0):
                active = paper_records(fake_runtime(store.snapshot(), market))["active"][0]
                self.assertIsNone(active["estimated_net_usd"], name)
                self.assertIn(active["unrealized_label"], ("Waiting for current price", "Waiting for USD conversion"), name)

    def test_smc_error_with_valid_quote_still_values_via_runtime_data(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        trade = self.open_trade(store, engine, manual_price=100.)
        market = {"BTC": {"symbol": "BTC/USDC", "quote": None, "error": "Perky SMC structure unavailable",
                          "account_conversion": fx(NOW)}}
        data = {"BTC": {"symbol": "BTC/USDC", "quote": {"bid": 105., "ask": 105.01, "asof_ms": NOW},
                        "errors": {"4h": "candles unavailable"}, "account_conversion": fx(NOW)}}
        with patch("time.time", return_value=NOW / 1000.0):
            active = paper_records(fake_runtime(store.snapshot(), market, data=data))["active"][0]
        self.assertEqual(active["mark_price"], 105.)
        self.assertAlmostEqual(active["estimated_net_usd"], expected_estimate(trade, 105., 1.0))

    def test_invalid_recorded_cost_is_unavailable_not_fx_blame(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        self.open_trade(store, engine, manual_price=100.)
        document = store.snapshot()
        document["assets"]["BTC"]["trades"][0]["fee_rate"] = .05
        with patch("time.time", return_value=NOW / 1000.0):
            active = paper_records(fake_runtime(document, self.market(bid=105.)))["active"][0]
        self.assertIsNone(active["estimated_net_usd"])
        self.assertEqual(active["unrealized_label"], "P/L unavailable")

    def test_closed_realized_pnl_unchanged_by_market_changes(self):
        store = NeuralStore(self.path, ASSETS, BASE_RULES)
        engine = NeuralEngine(ASSETS, BASE_RULES, store, model=FakeModel())
        trade = self.open_trade(store, engine, manual_price=100.)
        store.transaction(lambda d: close_trade(d, next(t for t in d["assets"]["BTC"]["trades"] if t["id"] == trade["id"]),
                                                110., NOW, "target", fx=fx(NOW)))
        saved = store.snapshot()["assets"]["BTC"]["trades"][-1]["realized_pnl"]
        for bid in (90., 130.):
            with patch("time.time", return_value=NOW / 1000.0):
                closed = paper_records(fake_runtime(store.snapshot(), self.market(bid=bid)))["closed"][0]
            self.assertEqual(closed["realized_pnl"], saved)
            self.assertNotIn("estimated_net_usd", closed)


class LivePaperPnlWebTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.settings = self.root / "settings.json"
        self.base = self.root / "state.json"
        self.rules = Rules(paper_floor=0, nn_limitations=False)
        self.settings.write_text(json.dumps({
            "assets": [{"name": "BTC", "symbol": "BTC/USDC", "enabled": True, "price_decimals": 2}],
            "strategy": asdict(self.rules), "refresh_seconds": 15}), encoding="utf-8")
        from adaptive_crypto.state_paths import open_stores
        from adaptive_crypto.runtime import DashboardRuntime
        from adaptive_crypto.web import create_app
        from tests.test_deribit_runtime import Spot, Model
        paper, positions = self.stack.enter_context(open_stores(
            self.base, ASSETS, self.rules, "sqlite", settings_path=self.settings))
        self.rt = DashboardRuntime(ASSETS, self.rules, paper, provider=Spot(),
                                   position_store=positions, settings_path=self.settings,
                                   gex_provider=lambda *args: {})
        self.rt.state_base = self.base
        self.rt.engine.model = Model()
        self.rt.engine.model_error = None
        self.rt.scan_once()
        reading = self.rt.engine.read("BTC", bars(NOW), NOW)["signal"]
        order = normalize_manual_order("a" * 32, "amount", 1000., manual_price=100., exit_mode="parente_only")
        self.rt.store.transaction(lambda d: open_manual_trade(
            d, "BTC", reading, quote(NOW, 100.), self.rules, NOW, order, fx=fx(NOW)))
        self.client = create_app(self.rt).test_client()

    def test_live_unrealized_and_waiting_state_preserve_exit_selection(self):
        before = copy.deepcopy(self.rt.store.snapshot())
        with patch("time.time", return_value=NOW / 1000.0):
            fresh = self.client.get("/paper-trading").get_data(as_text=True)
        self.assertIn("Unrealized · estimated exit costs", fresh)
        self.assertIn("Parente SELL only", fresh)
        self.assertNotIn("Waiting for current price", fresh)

        self.rt.market["BTC"]["quote"]["asof_ms"] = NOW - 40000
        self.rt.data["BTC"]["quote"]["asof_ms"] = NOW - 40000
        with patch("time.time", return_value=NOW / 1000.0):
            stale = self.client.get("/paper-trading").get_data(as_text=True)
        self.assertIn("Waiting for current price", stale)
        self.assertIn("Parente SELL only", stale)
        self.assertNotIn("Unrealized · estimated exit costs", stale)

        self.assertEqual(self.rt.store.snapshot(), before)
        validate(self.rt.store.snapshot())

    def test_live_unrealized_sign_changes_with_quote_and_keeps_state(self):
        from adaptive_crypto.web import money
        before = copy.deepcopy(self.rt.store.snapshot())

        def set_bid(bid):
            for container in (self.rt.market, self.rt.data):
                q = container.get("BTC", {}).get("quote")
                if isinstance(q, dict):
                    q["bid"] = bid
                    q["ask"] = bid + 0.01

        with patch("time.time", return_value=NOW / 1000.0):
            set_bid(90.)
            low_html = self.client.get("/paper-trading").get_data(as_text=True)
            low_est = paper_records(self.rt)["active"][0]["estimated_net_usd"]
            set_bid(130.)
            high_html = self.client.get("/paper-trading").get_data(as_text=True)
            high_est = paper_records(self.rt)["active"][0]["estimated_net_usd"]

        self.assertLess(low_est, 0.)
        self.assertGreater(high_est, 0.)
        self.assertIn(money(low_est), low_html)
        self.assertIn(money(high_est), high_html)
        self.assertNotEqual(money(low_est), money(high_est))
        self.assertIn("Unrealized · estimated exit costs", low_html)
        self.assertIn("Parente SELL only", low_html)
        self.assertIn("Parente SELL only", high_html)
        self.assertEqual(self.rt.store.snapshot(), before)
        validate(self.rt.store.snapshot())


if __name__ == "__main__":
    unittest.main()
