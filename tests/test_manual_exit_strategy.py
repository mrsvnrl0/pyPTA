"""Manual paper exit-strategy selection: normalization, execution and web wiring."""
from dataclasses import replace
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader

from adaptive_crypto.core import DataError, H4, M5, Rules
from adaptive_crypto.neural_engine import NeuralEngine, _fresh_choch_exit
from adaptive_crypto.neural_ledger import (NeuralStore, effective_exit_mode,
                                           normalize_manual_order, open_manual_trade, validate)
from adaptive_crypto.trade_records import paper_records, EXIT_MODE_LABELS
from tests.currency_fixtures import fx
from tests.test_combined_paper_strategy import ASSETS, NOW, RULES, bars, quote, FakeParente

ROOT = Path(__file__).resolve().parents[1]


def open_manual(store, engine, rules, request_id, exit_mode=None, now=NOW, price=100., budget=100.):
    reading = engine.read("BTC", bars(now), now)["signal"]
    order = normalize_manual_order(request_id, "amount", budget, exit_mode=exit_mode)
    store.transaction(lambda d: open_manual_trade(d, "BTC", reading, quote(now, price), rules, now, order, fx=fx(now)))
    return order


def choch_market(now, *, exit_long=True, status="ready", interval=M5, last_closed=None, asof=None):
    if last_closed is None:
        last_closed = (now // interval) * interval - 1
    if asof is None:
        asof = last_closed
    pine = {"status": status, "interval_ms": interval, "last_closed_ms": last_closed,
            "asof_ms": asof, "alerts": {"Exit Long": exit_long}}
    return {"pine_structure": pine}


class NormalizationTests(unittest.TestCase):
    def test_explicit_mode_is_canonicalized_and_legacy_round_trips(self):
        base = normalize_manual_order("a"*32, "amount", 100.)
        self.assertNotIn("exit_mode", base)
        with_mode = normalize_manual_order("a"*32, "amount", 100., exit_mode="choch_bos")
        self.assertEqual(with_mode["exit_mode"], "choch_bos")
        self.assertEqual(base, normalize_manual_order(**base))
        self.assertEqual(with_mode, normalize_manual_order(**with_mode))

    def test_invalid_mode_is_rejected(self):
        for bad in ("nope", "stop_tp3_parente_x", True, False, 5, ["choch_bos"], {"x": 1}):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                normalize_manual_order("a"*32, "amount", 100., exit_mode=bad)

    def test_effective_mode_falls_back_to_global(self):
        self.assertEqual(effective_exit_mode({"manual_order": {"exit_mode": "choch_bos"}}, "parente_only"), "choch_bos")
        self.assertEqual(effective_exit_mode({"manual_order": {}}, "parente_only"), "parente_only")
        self.assertEqual(effective_exit_mode({}, "stop_tp3_parente"), "stop_tp3_parente")


class ManualExitStrategyEngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "paper.json"
        self.rules = replace(RULES, smc_setup_minutes=5)
        self.store = NeuralStore(self.path, ASSETS, self.rules)
        self.model = FakeParente()
        self.engine = NeuralEngine(ASSETS, self.rules, self.store, model=self.model)

    def trades(self):
        return self.store.snapshot()["assets"]["BTC"]["trades"]

    def evaluate(self, now=NOW, price=100., smc=None, **kwargs):
        return self.engine.evaluate("BTC", kwargs.get("quote", quote(now, price)),
            kwargs.get("high", bars(now)), kwargs.get("low", bars(now, M5)), now,
            kwargs.get("errors"), smc_market=smc, neural_reading=kwargs.get("neural_reading"),
            fx_quote=kwargs.get("fx_quote", fx(now)))

    def test_parente_only_ignores_recorded_stop(self):
        open_manual(self.store, self.engine, self.rules, "a"*32, exit_mode="parente_only", now=NOW)
        self.evaluate(now=NOW + 1000, price=50.)
        self.assertEqual(self.trades()[0]["status"], "active")
        validate(self.store.snapshot())

    def test_stop_tp3_parente_honors_recorded_stop(self):
        open_manual(self.store, self.engine, self.rules, "a"*32, exit_mode="stop_tp3_parente", now=NOW)
        self.evaluate(now=NOW + 1000, price=50.)
        self.assertEqual(self.trades()[0]["exit_reason"], "stop")
        validate(self.store.snapshot())

    def test_fresh_postentry_choch_exits_manual_entry(self):
        open_manual(self.store, self.engine, self.rules, "a"*32, exit_mode="choch_bos", now=NOW)
        bar = ((NOW // M5) + 4) * M5
        self.evaluate(now=bar, price=100., smc=choch_market(bar, interval=M5))
        self.assertEqual(self.trades()[0]["exit_reason"], "choch_bos")
        validate(self.store.snapshot())

    def test_fresh_choch_exit_guard_rejects_bad_data(self):
        opened = NOW
        interval = M5
        bar = ((opened // interval) + 4) * interval
        last_closed = bar - 1
        good = {"status": "ready", "interval_ms": interval, "last_closed_ms": last_closed, "asof_ms": last_closed}
        self.assertTrue(_fresh_choch_exit(good, {"opened_ms": opened}, bar, interval))
        stale = ((opened // interval) - 1) * interval - 1
        self.assertFalse(_fresh_choch_exit({**good, "last_closed_ms": stale, "asof_ms": stale}, {"opened_ms": opened}, bar, interval))
        future = bar + interval
        self.assertFalse(_fresh_choch_exit({**good, "last_closed_ms": future - 1, "asof_ms": future - 1}, {"opened_ms": opened}, bar, interval))
        self.assertFalse(_fresh_choch_exit({**good, "last_closed_ms": bar, "asof_ms": bar}, {"opened_ms": opened}, bar, interval))
        self.assertFalse(_fresh_choch_exit({**good, "asof_ms": last_closed + 100}, {"opened_ms": opened}, bar, interval))
        self.assertFalse(_fresh_choch_exit({**good, "interval_ms": interval * 2}, {"opened_ms": opened}, bar, interval))
        self.assertFalse(_fresh_choch_exit({**good, "status": "pending"}, {"opened_ms": opened}, bar, interval))

    def test_legacy_manual_under_global_choch_closes_without_freshness_guard(self):
        rules = replace(RULES, paper_exit_mode="choch_bos", smc_setup_minutes=5)
        store = NeuralStore(Path(self.temp.name) / "legacy.json", ASSETS, rules)
        engine = NeuralEngine(ASSETS, rules, store, model=self.model)
        open_manual(store, engine, rules, "a"*32, exit_mode=None, now=NOW)
        stale = choch_market(NOW, interval=M5, last_closed=((NOW // M5) - 1) * M5 - 1,
                             asof=((NOW // M5) - 1) * M5 - 1)
        engine.evaluate("BTC", quote(NOW, 100.), bars(NOW), bars(NOW, M5), NOW, None,
                        smc_market=stale, fx_quote=fx(NOW))
        self.assertEqual(store.snapshot()["assets"]["BTC"]["trades"][0]["exit_reason"], "choch_bos")

    def test_mixed_manual_modes_close_independently_on_choch(self):
        rules = replace(RULES, nn_limitations=False, smc_setup_minutes=5)
        store = NeuralStore(Path(self.temp.name) / "mixed.json", ASSETS, rules)
        engine = NeuralEngine(ASSETS, rules, store, model=self.model)
        open_manual(store, engine, rules, "a"*32, exit_mode="choch_bos", now=NOW)
        open_manual(store, engine, rules, "b"*32, exit_mode="parente_only", now=NOW)
        bar = ((NOW // M5) + 4) * M5
        engine.evaluate("BTC", quote(bar, 100.), bars(bar), bars(bar, M5), bar, None,
                        smc_market=choch_market(bar, interval=M5), fx_quote=fx(bar))
        trades = {t["manual_order"]["request_id"]: t for t in store.snapshot()["assets"]["BTC"]["trades"]}
        self.assertEqual(trades["a"*32]["exit_reason"], "choch_bos")
        self.assertEqual(trades["b"*32]["status"], "active")

    def test_parente_sell_closes_only_non_choch_manual_entries(self):
        rules = replace(RULES, nn_limitations=False, smc_setup_minutes=5)
        store = NeuralStore(Path(self.temp.name) / "mixed.json", ASSETS, rules)
        engine = NeuralEngine(ASSETS, rules, store, model=self.model)
        open_manual(store, engine, rules, "a"*32, exit_mode="choch_bos", now=NOW)
        open_manual(store, engine, rules, "b"*32, exit_mode="parente_only", now=NOW)
        engine.model.label = "SELL"
        engine.cache.clear()
        later = NOW + H4
        engine.evaluate("BTC", quote(later, 100.), bars(later), bars(later, M5), later, None, fx_quote=fx(later))
        trades = {t["manual_order"]["request_id"]: t for t in store.snapshot()["assets"]["BTC"]["trades"]}
        self.assertEqual(trades["b"*32]["exit_reason"], "Parente SELL")
        self.assertEqual(trades["a"*32]["status"], "active")

    def test_persisted_choice_survives_reload_and_global_change(self):
        open_manual(self.store, self.engine, self.rules, "c"*32, exit_mode="choch_bos", now=NOW)
        new_rules = replace(self.rules, paper_exit_mode="parente_only")
        reopened = NeuralStore(self.path, ASSETS, new_rules)
        saved = reopened.snapshot()["assets"]["BTC"]["trades"][0]
        self.assertEqual(saved["manual_order"]["exit_mode"], "choch_bos")
        self.assertEqual(effective_exit_mode(saved, "parente_only"), "choch_bos")
        validate(reopened.snapshot())


class ManualExitStrategyWebTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.settings = self.root / "settings.json"
        self.base = self.root / "state.json"
        self.rules = Rules(paper_floor=0)
        self.save_settings(self.rules)
        from adaptive_crypto.state_paths import open_stores
        from adaptive_crypto.runtime import DashboardRuntime
        from tests.test_deribit_runtime import Spot, Model
        paper, positions = self.stack.enter_context(open_stores(self.base, ASSETS, self.rules, "sqlite", settings_path=self.settings))
        self.rt = DashboardRuntime(ASSETS, self.rules, paper, provider=Spot(), position_store=positions,
                                   settings_path=self.settings, gex_provider=lambda *args: {})
        self.rt.state_base = self.base
        self.rt.engine.model = Model()
        self.rt.engine.model_error = None

    def save_settings(self, rules):
        from dataclasses import asdict
        self.settings.write_text(json.dumps({
            "assets": [{"name": "BTC", "symbol": "BTC/USDC", "enabled": True, "price_decimals": 2}],
            "strategy": asdict(rules), "refresh_seconds": 15}), encoding="utf-8")

    def test_form_renders_all_exit_choices_and_default(self):
        env = Environment(loader=FileSystemLoader(ROOT / "adaptive_crypto" / "templates"))
        env.globals.update(account_money=lambda value, places=2: f"{float(value):.{places}f} USD",
                           num=lambda value, places=2: str(value), url_for=lambda name, **kw: "/" + name)
        for mode, label in (("stop_tp3_parente", "Parente SELL and recorded stop"),
                            ("choch_bos", "SMC CHoCH/BOS reversal and recorded stop"),
                            ("parente_only", "Parente SELL only")):
            s = {"is_neural": True, "holdings": {"positions": []}, "portfolio": {"cash": 1000},
                 "rules": {"slippage_rate": 0.001, "nn_limitations": True, "paper_exit_mode": mode}}
            html = env.get_template("manual_paper_entry.html").render(s=s, assets=ASSETS,
                  request=SimpleNamespace(args={}), csrf_token="token", paper_request_id="a"*32)
            self.assertIn('value="' + mode + '"', html)
            self.assertIn(label, html)
            self.assertIn('<option value="' + mode + '" selected>', html)

    def test_paper_table_shows_effective_exit_strategy(self):
        env = Environment(loader=FileSystemLoader(ROOT / "adaptive_crypto" / "templates"))
        env.globals.update(
            money=lambda value, places=2, currency=None: "—" if value is None else f"{float(value):.{places}f} {currency}",
            account_money=lambda value, places=2: f"{float(value):.{places}f} USD",
            measure=str, num=lambda value, places=2: str(value), time=str,
            url_for=lambda name, **kw: "/" + name)

        def trade(mode, label, stop=90.):
            return {"asset": "BTC", "symbol": "BTC/USDC", "side": "long", "id": "a"*24,
                    "paper_key": "key", "model": "NN", "model_id": "m"*64, "model_active": True,
                    "status": "active", "entry": 100., "quantity": 1., "stop": stop,
                    "opened_ms": 1, "realized_pnl": 0., "entry_origin": "manual",
                    "manual_order": {"source_position_id": None, "exit_mode": mode},
                    "exit_mode": mode, "exit_mode_label": label, "collateral": 100., "entry_fee": 1.}

        html = env.get_template("paper_trade_table.html").render(
            paper_rows=[trade("parente_only", "Parente SELL only")], digits={"BTC": 2})
        self.assertIn("Manual paper entry · Parente SELL only", html)
        self.assertIn("Exit strategy", html)
        self.assertIn("(recorded, not monitored)", html)
        self.assertNotIn("NN-managed", html)

        html = env.get_template("paper_trade_table.html").render(
            paper_rows=[trade("choch_bos", "SMC CHoCH/BOS reversal and recorded stop")], digits={"BTC": 2})
        self.assertIn("Manual paper entry · SMC CHoCH/BOS reversal and recorded stop", html)
        self.assertNotIn("(recorded, not monitored)", html)

    def test_api_accepts_exit_mode_and_persists(self):
        from adaptive_crypto.web import create_app
        client = create_app(self.rt).test_client()
        self.assertEqual(client.get("/").status_code, 200)
        with client.session_transaction() as session:
            token = session["csrf_token"]
        response = client.post("/api/paper-positions", json={
            "asset": "BTC", "request_id": "c"*32, "budget_mode": "amount",
            "budget_usd": 100, "exit_mode": "choch_bos", "csrf_token": token})
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        trade = self.rt.store.snapshot()["assets"]["BTC"]["trades"][0]
        self.assertEqual(trade["manual_order"]["exit_mode"], "choch_bos")

    def test_form_post_accepts_exit_mode(self):
        from adaptive_crypto.web import create_app
        client = create_app(self.rt).test_client()
        self.assertEqual(client.get("/").status_code, 200)
        with client.session_transaction() as session:
            token = session["csrf_token"]
        response = client.post("/api/paper-positions", data={
            "asset": "BTC", "request_id": "c"*32, "budget_mode": "amount",
            "budget_usd": "100", "exit_mode": "choch_bos", "csrf_token": token},
            headers={"Accept": "application/json"})
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        trade = self.rt.store.snapshot()["assets"]["BTC"]["trades"][0]
        self.assertEqual(trade["manual_order"]["exit_mode"], "choch_bos")

    def test_invalid_mode_rejected_without_ledger_change(self):
        from adaptive_crypto.web import create_app
        client = create_app(self.rt).test_client()
        self.assertEqual(client.get("/").status_code, 200)
        with client.session_transaction() as session:
            token = session["csrf_token"]
        response = client.post("/api/paper-positions", json={
            "asset": "BTC", "request_id": "d"*32, "budget_mode": "amount",
            "budget_usd": 100, "exit_mode": "bogus", "csrf_token": token})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.rt.store.snapshot()["assets"]["BTC"]["trades"], [])

    def test_retry_idempotent_and_changed_strategy_conflicts(self):
        from adaptive_crypto.manual_paper import create_manual_paper
        trade, created = create_manual_paper(self.rt, "BTC", request_id="e"*32,
                                             budget_mode="amount", budget_usd=100, exit_mode="choch_bos")
        self.assertTrue(created)
        again, again_created = create_manual_paper(self.rt, "BTC", request_id="e"*32,
                                                   budget_mode="amount", budget_usd=100, exit_mode="choch_bos")
        self.assertFalse(again_created)
        self.assertEqual(trade["id"], again["id"])
        with self.assertRaises(DataError):
            create_manual_paper(self.rt, "BTC", request_id="e"*32,
                                budget_mode="amount", budget_usd=100, exit_mode="parente_only")

    def test_trade_records_show_effective_exit_label(self):
        from adaptive_crypto.manual_paper import create_manual_paper
        create_manual_paper(self.rt, "BTC", request_id="f"*32,
                            budget_mode="amount", budget_usd=100, exit_mode="parente_only")
        active = paper_records(self.rt)["active"]
        self.assertEqual(active[0]["exit_mode"], "parente_only")
        self.assertEqual(active[0]["exit_mode_label"], EXIT_MODE_LABELS["parente_only"])


if __name__ == "__main__":
    unittest.main()
