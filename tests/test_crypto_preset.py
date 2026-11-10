"""Balanced crypto preset coherence and 1H validation/metadata checks."""
import unittest

from adaptive_crypto.core import DataError, Rules
from adaptive_crypto.crypto_preset import CRYPTO_PRESET
from adaptive_crypto.perky_smc import PerkySettings
from adaptive_crypto.settings_editor import CHOICES
from adaptive_crypto.deribit_market_data import RESOLUTIONS
from adaptive_crypto.binance_spot_data import INTERVALS


class PresetCoherenceTests(unittest.TestCase):
    def test_rules_defaults_match_crypto_preset(self):
        defaults = Rules()
        for key, value in CRYPTO_PRESET.items():
            self.assertEqual(getattr(defaults, key), value, key)

    def test_source_perky_settings_remain_published(self):
        settings = PerkySettings()
        self.assertEqual(settings.sweep_len, 5)
        self.assertEqual(settings.internal_len, 5)
        self.assertEqual(settings.min_score, 4)
        self.assertEqual(settings.cooldown_bars, 25)

    def test_one_hour_accepted_and_unsupported_rejected(self):
        Rules(smc_setup_minutes=60).validate()
        with self.assertRaises(DataError):
            Rules(smc_setup_minutes=120).validate()

    def test_one_hour_choice_and_provider_support(self):
        self.assertIn(60, [value for value, _ in CHOICES["smc_setup_minutes"]])
        self.assertEqual(RESOLUTIONS[3_600_000], "60")
        self.assertEqual(INTERVALS[3_600_000], "1h")

    def test_settings_reject_bool_and_string_types(self):
        for bad in (True, "60", 60.0, None):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                Rules(smc_setup_minutes=bad).validate()
        for bad in ("240", True, 240.0):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                Rules(smc_reach_bias_minutes=bad).validate()
        for bad in ("5", True, None):
            with self.subTest(bad=bad), self.assertRaises(DataError):
                Rules(perky_min_score=bad).validate()

    def test_60m_holding_target_validates(self):
        from adaptive_crypto.holding_targets import validate_holding_target
        level = 110.0
        buffer = 10.0
        position = {
            "id": "a" * 32, "symbol": "BTC/USDC", "side": "long", "entry": 100.0,
            "opened_ms": 1000,
            "take_profit": {"state": "watching", "liquidity_price": level,
                            "price": level * (1 + buffer / 10000),
                            "sweep_buffer_bps": buffer, "selected_ms": 2000,
                            "pivot_ms": 1500, "setup_minutes": 60, "reached_ms": None,
                            "selection": {"method": "smc", "liquidity_price": level,
                                          "selected_ms": 2000, "matches": []}},
        }
        validate_holding_target(position)


class RuntimeMetadataTests(unittest.TestCase):
    def test_snapshot_setup_minutes_tracks_rules(self):
        from tests.test_deribit_runtime import Spot, ASSETS, NOW
        from adaptive_crypto.neural_ledger import NeuralStore
        from adaptive_crypto.runtime import DashboardRuntime
        import tempfile, json
        from pathlib import Path

        rules = Rules(smc_setup_minutes=60, fee_rate=0.001, paper_floor=0)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings_path = directory / "settings.json"
            settings_path.write_text(json.dumps({
                "assets": [{"name": "BTC", "symbol": "BTC/USDC", "enabled": True, "price_decimals": 2}],
                "strategy": {"smc_setup_minutes": 60, "smc_reach_bias_minutes": 240,
                             "smc_reachability_mode": "advisory"},
                "refresh_seconds": 15,
            }))
            store = NeuralStore(directory / "state.neural.json", ASSETS, rules)
            runtime = DashboardRuntime(ASSETS, rules, store, provider=Spot(),
                                       settings_path=settings_path, gex_provider=lambda _: {})
            runtime.gex.snapshot = lambda _: {"status": "unavailable", "error": "No fixture options"}
            runtime.scan_once()
            snapshot = runtime.snapshot()
            self.assertEqual(snapshot["setup_minutes"], 60)
            self.assertEqual(snapshot["entry_minutes"], 5)


class EmptyContextTests(unittest.TestCase):
    def test_empty_context_does_not_fabricate_htf(self):
        from adaptive_crypto.core import H4
        from adaptive_crypto.perky_smc import _PerkyEngine, settings_from_rules
        from adaptive_crypto.core import Candle
        end = (1_800_000_000_000 // H4) * H4
        bars = [Candle(end - (20 - i) * H4, 100.0, 101.0, 99.0, 100.5, 1000.0, H4) for i in range(20)]
        engine = _PerkyEngine(bars, settings_from_rules(Rules()), context_feeds={})
        self.assertTrue(all(not frame for frame in engine.htf_bias))


class MtfIntegrationTests(unittest.TestCase):
    def test_runtime_fetches_context_feeds_and_keeps_parente_h4(self):
        from tests.test_deribit_runtime import Spot, ASSETS, NOW, Binance, Model
        from adaptive_crypto.core import H4, M5, M15
        from adaptive_crypto.neural_ledger import NeuralStore
        from adaptive_crypto.runtime import DashboardRuntime
        import tempfile, json
        from pathlib import Path

        rules = Rules(smc_setup_minutes=60, fee_rate=0.001, paper_floor=0)
        provider = Spot()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            settings_path = directory / "settings.json"
            settings_path.write_text(json.dumps({
                "assets": [{"name": "BTC", "symbol": "BTC/USDC", "enabled": True, "price_decimals": 2}],
                "strategy": {"smc_setup_minutes": 60, "smc_reach_bias_minutes": 240,
                             "smc_reachability_mode": "advisory"},
                "refresh_seconds": 15,
            }))
            store = NeuralStore(directory / "state.neural.json", ASSETS, rules)
            runtime = DashboardRuntime(ASSETS, rules, store, provider=provider,
                                       settings_path=settings_path, gex_provider=lambda _: {})
            runtime.gex.snapshot = lambda _: {"status": "unavailable", "error": "No fixture options"}
            runtime.gex.diagnostics = lambda now_ms=None: {"BTC": {"status": "unavailable", "error": "No fixture options"}}
            model = Model()
            runtime.engine.model = model
            runtime.engine.model_error = None
            runtime.neural_feature_provider = Binance()
            runtime.engine.feature_provider = runtime.neural_feature_provider
            runtime.scan_once()
            intervals = {interval for _, interval in provider.requested}
            self.assertTrue({M15, 3_600_000, H4, M5} <= intervals)
            chart = runtime.pine_charts["BTC"]
            self.assertEqual(chart["interval_ms"], 3_600_000)
            self.assertEqual(chart["structure"]["status"], "ready")
            self.assertEqual(chart["structure"]["perky"]["status"], "ready")
            # Parente still reads the Binance 4H feed, not the SMC context feeds.
            self.assertEqual(model.prices, [200.])

    def test_context_feeds_yield_all_four_frames(self):
        from adaptive_crypto.core import H4, M15
        from adaptive_crypto.perky_smc import _PerkyEngine, settings_from_rules
        from tests.test_deribit_runtime import bars
        chart = bars(3_600_000)
        feeds = {M15: bars(M15), 3_600_000: chart, H4: bars(H4)}
        engine = _PerkyEngine(chart, settings_from_rules(Rules(smc_setup_minutes=60)), context_feeds=feeds)
        self.assertEqual(len(engine.htf_bias[-1]), 4)


if __name__ == "__main__":
    unittest.main()
