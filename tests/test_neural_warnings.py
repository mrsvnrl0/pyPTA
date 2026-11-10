"""Deduplication and persistence of neural state warnings."""

import copy
import json
import unittest
from dataclasses import replace

from adaptive_crypto.core import H4
from adaptive_crypto.neural_ledger import open_combined_trade, prepare_neural, validate
from tests.currency_fixtures import fx
from tests.neural_fixtures import ASSETS, NOW, RULES, qualified_market, quote


SETTINGS_WARNING = "Settings changed; recorded neural entries, stops, costs and consumed candles remain fixed."


def signal():
    return {"label": "BUY", "signal_end": NOW // H4 * H4 - 1, "model_id": "a" * 64,
            "probabilities": {"BUY": .8, "HOLD": .1, "SELL": .1}}


def changed_rules():
    return replace(RULES, fee_rate=.002)


class NeuralWarningTests(unittest.TestCase):
    def test_repeated_settings_change_does_not_duplicate_warning(self):
        fresh, _ = prepare_neural(None, ASSETS, RULES)
        changed = changed_rules()
        first, _ = prepare_neural(json.dumps(fresh).encode(), ASSETS, changed)
        self.assertEqual(first["warnings"].count(SETTINGS_WARNING), 1)

        second, _ = prepare_neural(json.dumps(first).encode(), ASSETS, changed)
        self.assertEqual(second["warnings"].count(SETTINGS_WARNING), 1)

        third, _ = prepare_neural(json.dumps(second).encode(), ASSETS, replace(changed, slippage_rate=.001))
        self.assertEqual(third["warnings"].count(SETTINGS_WARNING), 1)

    def test_existing_duplicates_normalized_while_distinct_retained(self):
        fresh, _ = prepare_neural(None, ASSETS, RULES)
        fresh["warnings"] = [SETTINGS_WARNING, SETTINGS_WARNING, "A distinct retained notice"]
        prepared, _ = prepare_neural(json.dumps(fresh).encode(), ASSETS, changed_rules())
        self.assertEqual(prepared["warnings"].count(SETTINGS_WARNING), 1)
        self.assertIn("A distinct retained notice", prepared["warnings"])
        self.assertEqual(prepared["warnings"].index(SETTINGS_WARNING), 0)

    def test_recorded_trades_and_consumed_unaffected_by_settings_change(self):
        document, _ = prepare_neural(None, ASSETS, RULES)
        open_combined_trade(document, "BTC", signal(), qualified_market()["suggestion"],
                            quote(NOW, 100.), RULES, NOW, fx=fx(NOW, "USDC", 1.0))
        before_assets = copy.deepcopy(document["assets"])
        self.assertTrue(before_assets["BTC"]["trades"])
        self.assertTrue(before_assets["BTC"]["consumed"])

        prepared, _ = prepare_neural(json.dumps(document).encode(), ASSETS, changed_rules())
        self.assertEqual(prepared["assets"], before_assets)
        self.assertIn(SETTINGS_WARNING, prepared["warnings"])
        validate(prepared)


if __name__ == "__main__":
    unittest.main()
