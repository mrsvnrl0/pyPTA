"""Purge clears positions and candle data while preserving every setting."""
import json
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from adaptive_crypto.core import DataError, H4, Rules
from adaptive_crypto.administration import purge_database, apply_settings, _clear_purge_caches
from adaptive_crypto.manual_paper import create_manual_paper
from adaptive_crypto.state_paths import open_stores
from adaptive_crypto.runtime import DashboardRuntime
from adaptive_crypto.deribit_market_data import DeribitMarketData
from adaptive_crypto.binance_spot_data import BinanceSpotMarketData
from adaptive_crypto.binance_market_data import BinanceParenteFeed
from adaptive_crypto.market_feed import DashboardMarketData
from tests.test_deribit_runtime import ASSETS, NOW, Model, Spot


def _settings_bytes(assets, rules, refresh):
    document = {"assets": [{"name": name, "symbol": cfg["symbol"], "enabled": True,
                            "price_decimals": cfg["price_decimals"]}
                           for name, cfg in assets.items()],
                "strategy": asdict(rules), "refresh_seconds": refresh}
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


class ResetSpy:
    def __init__(self):
        self.resets = 0

    def reset_candle_cache(self):
        self.resets += 1


class PreferenceSpot(Spot):
    def __init__(self):
        super().__init__()
        self.preference = "deribit_first"
        self.reset_calls = 0

    def set_preference(self, preference):
        self.preference = preference

    def reset_candle_cache(self):
        self.reset_calls += 1


class PurgePreservesSettingsTests(unittest.TestCase):
    def _runtime(self, backend, applied_rules, applied_refresh, assets=ASSETS,
                 pending_rules=None, pending_refresh=None, provider=None):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        settings = root / "settings.json"
        base = root / "state.json"
        pending = pending_rules if pending_rules is not None else applied_rules
        pending_refresh = pending_refresh if pending_refresh is not None else applied_refresh
        settings.write_bytes(_settings_bytes(assets, pending, pending_refresh))
        paper, positions = stack.enter_context(open_stores(base, assets, applied_rules, backend,
                                                           settings_path=settings))
        supplied = provider if provider is not None else Spot()
        runtime = DashboardRuntime(assets, applied_rules, paper, refresh=applied_refresh,
                                   provider=supplied, position_store=positions,
                                   settings_path=settings, gex_provider=lambda *args: {})
        runtime.state_base = base
        runtime.engine.model = Model()
        return runtime, settings

    def _open_position(self, runtime):
        runtime.positions.open_position(ASSETS, "BTC", "long", 100, 1, "a" * 32, NOW)

    def test_purge_preserves_settings_and_resets_equity_sqlite(self):
        applied = Rules(paper_floor=100.0, paper_equity=5000.0)
        pending = replace(applied, paper_equity=9000.0, market_data_source="binance")
        runtime, settings = self._runtime("sqlite", applied, 15, pending_rules=pending, pending_refresh=42)
        before = settings.read_bytes()
        self._open_position(runtime)
        purge_database(runtime, runtime.generation)
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(runtime.assets, ASSETS)
        self.assertEqual(runtime.rules, applied)
        self.assertEqual(runtime.refresh, 15)
        self.assertFalse(runtime.paused)
        self.assertEqual(runtime.positions.snapshot()["positions"], [])
        self.assertEqual(runtime.store.snapshot()["cash"], applied.paper_equity)
        self.assertNotEqual(runtime.store.snapshot()["cash"], pending.paper_equity)

    def test_purge_preserves_settings_and_resets_equity_json(self):
        applied = Rules(paper_floor=100.0, paper_equity=5000.0)
        pending = replace(applied, paper_equity=9000.0, market_data_source="binance")
        runtime, settings = self._runtime("json", applied, 15, pending_rules=pending, pending_refresh=42)
        before = settings.read_bytes()
        self._open_position(runtime)
        purge_database(runtime, runtime.generation)
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(runtime.rules, applied)
        self.assertEqual(runtime.positions.snapshot()["positions"], [])
        self.assertEqual(runtime.store.snapshot()["cash"], applied.paper_equity)

    def test_purge_clears_manual_trade_and_progress(self):
        applied = Rules(paper_floor=0, paper_equity=1000.0)
        runtime, _ = self._runtime("sqlite", applied, 15)
        trade, created = create_manual_paper(runtime, "BTC", request_id="b" * 32,
                                             budget_mode="amount", budget_usd=100)
        self.assertTrue(created)
        snapshot = runtime.store.snapshot()
        self.assertLess(snapshot["cash"], applied.paper_equity)
        self.assertEqual(snapshot["assets"]["BTC"]["trades"][0]["id"], trade["id"])

        def seed(document):
            row = document["assets"]["BTC"]
            row["last_signal_end"] = (NOW // H4) * H4 - 1
            row["consumed"] = ["smc:setup-abc"]
            document["outbox"].append({"id": "seed-event-1", "kind": "telegram",
                                       "status": "queued", "text": "seeded",
                                       "created_ms": NOW, "retry_ms": NOW, "attempts": 0})
        runtime.store.transaction(seed)
        snapshot = runtime.store.snapshot()
        self.assertGreater(snapshot["assets"]["BTC"]["last_signal_end"], 0)
        self.assertEqual(snapshot["assets"]["BTC"]["consumed"], ["smc:setup-abc"])
        self.assertEqual(len(snapshot["outbox"]), 1)

        purge_database(runtime, runtime.generation)
        snapshot = runtime.store.snapshot()
        self.assertEqual(snapshot["cash"], applied.paper_equity)
        self.assertEqual(snapshot["assets"]["BTC"]["trades"], [])
        self.assertEqual(snapshot["assets"]["BTC"]["consumed"], [])
        self.assertEqual(snapshot["assets"]["BTC"]["last_signal_end"], 0)
        self.assertEqual(snapshot["outbox"], [])

    def test_purge_preserves_provider_preference_and_connections_references(self):
        applied = Rules(paper_floor=0, market_data_source="deribit_first")
        provider = PreferenceSpot()
        provider.set_preference("binance")
        runtime, settings = self._runtime("sqlite", applied, 15, provider=provider)
        before = settings.read_bytes()
        connections = runtime.connections
        credentials = runtime.deribit_credentials
        deribit_client = runtime.deribit
        engine = runtime.engine
        purge_database(runtime, runtime.generation)
        self.assertEqual(provider.preference, "binance")
        self.assertEqual(provider.reset_calls, 1)
        self.assertEqual(settings.read_bytes(), before)
        self.assertIs(runtime.provider, provider)
        self.assertIs(runtime.connections, connections)
        self.assertIs(runtime.deribit_credentials, credentials)
        self.assertIs(runtime.deribit, deribit_client)
        self.assertIs(runtime.engine, engine)

    def test_purge_seeds_from_active_runtime_rules_not_persisted_context(self):
        applied = Rules(paper_floor=0, paper_equity=5000.0)
        runtime, _ = self._runtime("sqlite", applied, 15)
        active = replace(runtime.rules, paper_equity=7777.0)
        runtime.rules = active
        purge_database(runtime, runtime.generation)
        self.assertEqual(runtime.store.snapshot()["cash"], 7777.0)
        self.assertEqual(runtime.store.snapshot()["initial_equity"], 7777.0)
        info = runtime.store._backend.database.information()["contexts"]
        self.assertEqual(info["neural"]["rules"], asdict(active))

    def test_purge_contexts_survive_reopen_sqlite(self):
        applied = Rules(paper_floor=0, paper_equity=2500.0, market_mode="margin")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "settings.json"
            base = root / "state.json"
            settings.write_bytes(_settings_bytes(ASSETS, applied, 15))
            with open_stores(base, ASSETS, applied, "sqlite", settings_path=settings) as (paper, positions):
                runtime = DashboardRuntime(ASSETS, applied, paper, provider=Spot(),
                                           position_store=positions, settings_path=settings,
                                           gex_provider=lambda *args: {})
                runtime.state_base = base
                runtime.engine.model = Model()
                self._open_position(runtime)
                purge_database(runtime, runtime.generation)
                info = runtime.store._backend.database.information()["contexts"]
                self.assertEqual(info["neural"]["rules"], asdict(applied))
                self.assertEqual(info["neural"]["assets"], ASSETS)
                self.assertEqual(info["positions"]["market_mode"], "margin")
            with open_stores(base, ASSETS, applied, "sqlite", settings_path=settings) as (paper, positions):
                self.assertEqual(paper.snapshot()["cash"], 2500.0)
                self.assertEqual(paper.snapshot()["assets"]["BTC"]["trades"], [])
                self.assertEqual(positions.snapshot()["positions"], [])

    def test_purge_contexts_survive_reopen_json(self):
        applied = Rules(paper_floor=0, paper_equity=2500.0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "settings.json"
            base = root / "state.json"
            settings.write_bytes(_settings_bytes(ASSETS, applied, 15))
            with open_stores(base, ASSETS, applied, "json", settings_path=settings) as (paper, positions):
                runtime = DashboardRuntime(ASSETS, applied, paper, provider=Spot(),
                                           position_store=positions, settings_path=settings,
                                           gex_provider=lambda *args: {})
                runtime.state_base = base
                runtime.engine.model = Model()
                self._open_position(runtime)
                purge_database(runtime, runtime.generation)
            with open_stores(base, ASSETS, applied, "json", settings_path=settings) as (paper, positions):
                self.assertEqual(paper.snapshot()["cash"], 2500.0)
                self.assertEqual(paper.snapshot()["assets"]["BTC"]["trades"], [])
                self.assertEqual(positions.snapshot()["positions"], [])

    def test_purge_preserves_paused_state_and_apply_resumes(self):
        applied = Rules(paper_floor=0)
        unpaused, _ = self._runtime("sqlite", applied, 15)
        purge_database(unpaused, unpaused.generation)
        self.assertFalse(unpaused.paused)
        self.assertNotIn("monitoring_paused", unpaused.store.snapshot())

        paused, _ = self._runtime("sqlite", applied, 15)
        paused.paused = True
        purge_database(paused, paused.generation)
        self.assertTrue(paused.paused)
        self.assertIs(paused.store.snapshot().get("monitoring_paused"), True)
        apply_settings(paused, paused.generation)
        self.assertFalse(paused.paused)

    def test_purge_clears_seeded_caches_and_preserves_catalogs_sessions(self):
        applied = Rules(paper_floor=0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / "settings.json"
            base = root / "state.json"
            settings.write_bytes(_settings_bytes(ASSETS, applied, 15))
            with open_stores(base, ASSETS, applied, "sqlite", settings_path=settings) as (paper, positions):
                runtime = DashboardRuntime(ASSETS, applied, paper, provider=None,
                                           position_store=positions, settings_path=settings,
                                           gex_provider=lambda *args: {})
                runtime.state_base = base
                model = Model()
                runtime.engine.model = model
                deribit = runtime.provider.deribit
                binance = runtime.provider.binance
                feed = runtime.neural_feature_provider
                deribit.cache[("BTC/USDC", "BTC_USDC-PERPETUAL", H4)] = [object()]
                deribit._catalog = (0, {"BTC/USDC": {"instrument": "BTC_USDC-PERPETUAL"}})
                binance._cache[("BTC/USDC", H4)] = [object()]
                binance._catalog = (0, {"BTC/USDC": "BTCUSDC"})
                feed._cache["BTCUSDT"] = [object()]
                feed._symbols["BTCUSDT"] = 0.0
                runtime.engine.cache[("BTC", "m", "s", 1)] = {"label": "BUY"}
                runtime.structure_baselined.add("BTC")
                purge_database(runtime, runtime.generation)
                self.assertEqual(deribit.cache, {})
                self.assertEqual(binance._cache, {})
                self.assertEqual(feed._cache, {})
                self.assertEqual(runtime.engine.cache, {})
                self.assertEqual(runtime.structure_baselined, set())
                self.assertIn("BTC/USDC", deribit._catalog[1])
                self.assertIn("BTC/USDC", binance._catalog[1])
                self.assertIn("BTCUSDT", feed._symbols)
                self.assertIs(runtime.engine.model, model)
                self.assertIsNotNone(deribit.client)
                self.assertIsNotNone(binance.session)
                self.assertIsNotNone(feed.session)

    def test_purge_backup_failure_does_not_clear_or_mutate(self):
        applied = Rules(paper_floor=0)
        runtime, _ = self._runtime("sqlite", applied, 15)
        self._open_position(runtime)
        runtime.engine.cache[("BTC", "m", "s", 1)] = {"label": "BUY"}
        runtime.structure_baselined.add("BTC")
        before_positions = runtime.positions.snapshot()
        before_cash = runtime.store.snapshot()["cash"]
        with patch("adaptive_crypto.administration.backup_runtime",
                   side_effect=DataError("backup failed")):
            with self.assertRaises(DataError):
                purge_database(runtime, runtime.generation)
        self.assertEqual(runtime.positions.snapshot()["positions"], before_positions["positions"])
        self.assertEqual(runtime.store.snapshot()["cash"], before_cash)
        self.assertEqual(runtime.engine.cache, {("BTC", "m", "s", 1): {"label": "BUY"}})
        self.assertEqual(runtime.structure_baselined, {"BTC"})

    def test_clear_purge_caches_dedupes_and_clears_engine_structure(self):
        class FakeRuntime:
            provider = ResetSpy()
            neural_feature_provider = provider
            engine = type("Engine", (), {"cache": {"x": 1}})()
            structure_baselined = {"BTC"}

        runtime = FakeRuntime()
        _clear_purge_caches(runtime)
        self.assertEqual(runtime.provider.resets, 1)
        self.assertEqual(runtime.engine.cache, {})
        self.assertEqual(runtime.structure_baselined, set())


class ResetCandleCacheTests(unittest.TestCase):
    def test_deribit_clears_cache_only(self):
        feed = DeribitMarketData(client=object())
        feed.cache["key"] = [object()]
        feed._catalog = (0, {"BTC/USDC": {}})
        feed._indices = (0, {"btc_usdc"})
        feed.clock_sample = (0, NOW)
        feed.reset_candle_cache()
        self.assertEqual(feed.cache, {})
        self.assertIn("BTC/USDC", feed._catalog[1])
        self.assertEqual(feed._indices[1], {"btc_usdc"})
        self.assertEqual(feed.clock_sample, (0, NOW))

    def test_binance_spot_clears_cache_only(self):
        feed = BinanceSpotMarketData()
        self.addCleanup(feed.close)
        feed._cache["key"] = [object()]
        feed._catalog = (0, {"BTC/USDC": "BTCUSDC"})
        feed._clock = (0, NOW)
        session = feed.session
        feed.reset_candle_cache()
        self.assertEqual(feed._cache, {})
        self.assertEqual(feed._catalog[1], {"BTC/USDC": "BTCUSDC"})
        self.assertEqual(feed._clock, (0, NOW))
        self.assertIs(feed.session, session)

    def test_parente_clears_cache_only(self):
        feed = BinanceParenteFeed()
        self.addCleanup(feed.close)
        feed._cache["BTCUSDT"] = [object()]
        feed._symbols["BTCUSDT"] = 0.0
        feed._clock = (NOW, 0.0)
        session = feed.session
        feed.reset_candle_cache()
        self.assertEqual(feed._cache, {})
        self.assertEqual(feed._symbols, {"BTCUSDT": 0.0})
        self.assertEqual(feed._clock, (NOW, 0.0))
        self.assertIs(feed.session, session)

    def test_dashboard_routes_to_both_providers(self):
        deribit, binance = ResetSpy(), ResetSpy()
        feed = DashboardMarketData(deribit=deribit, binance=binance)
        feed.reset_candle_cache()
        self.assertEqual(deribit.resets, 1)
        self.assertEqual(binance.resets, 1)


if __name__ == "__main__":
    unittest.main()
