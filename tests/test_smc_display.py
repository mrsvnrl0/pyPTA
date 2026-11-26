import unittest

from adaptive_crypto.smc_runtime import display_order_blocks, display_zones


class DisplayZoneTests(unittest.TestCase):
    def test_keeps_newest_non_nested_zones_per_side(self):
        zones = [
            {"kind": "OB", "side": "long", "low": 100, "high": 110, "known_ms": 5},
            {"kind": "OB", "side": "long", "low": 101, "high": 109, "known_ms": 4},
            {"kind": "OB", "side": "long", "low": 90, "high": 95, "known_ms": 3},
            {"kind": "OB", "side": "long", "low": 80, "high": 85, "known_ms": 2},
            {"kind": "OB", "side": "long", "low": 70, "high": 75, "known_ms": 1},
            {"kind": "OB", "side": "short", "low": 120, "high": 130, "known_ms": 6},
            {"kind": "FVG", "side": "long", "low": 99, "high": 101, "known_ms": 7},
        ]
        result = display_zones(zones, per_side=2)
        long_blocks = [z["known_ms"] for z in result if z["kind"] == "OB" and z["side"] == "long"]
        short_blocks = [z["known_ms"] for z in result if z["kind"] == "OB" and z["side"] == "short"]
        gaps = [z["known_ms"] for z in result if z["kind"] == "FVG"]
        self.assertEqual(long_blocks, [5, 3])
        self.assertEqual(short_blocks, [6])
        self.assertEqual(gaps, [7])

    def test_partial_overlaps_are_kept(self):
        zones = [
            {"kind": "OB", "side": "long", "low": 100, "high": 110, "known_ms": 2},
            {"kind": "OB", "side": "long", "low": 105, "high": 115, "known_ms": 1},
        ]
        self.assertEqual(len(display_zones(zones)), 2)

    def test_invalid_and_unknown_zones_are_skipped(self):
        zones = [
            {"kind": "OB", "side": "long", "low": "bad", "high": 10, "known_ms": 1},
            {"kind": "OB", "side": "long", "low": 5, "high": 4, "known_ms": 1},
            {"kind": "OTHER", "side": "long", "low": 1, "high": 2, "known_ms": 1},
            "not-a-zone",
            None,
        ]
        self.assertEqual(display_zones(zones), [])

    def test_does_not_mutate_strategy_input(self):
        zones = [{"kind": "OB", "side": "long", "low": 1, "high": 2, "known_ms": 1}]
        before = [dict(zone) for zone in zones]
        display_zones(zones)
        self.assertEqual(zones, before)

    def test_blank_input_is_empty(self):
        self.assertEqual(display_zones(None), [])
        self.assertEqual(display_zones([]), [])

    def test_order_blocks_exclude_gaps_and_legacy_zones_count_as_blocks(self):
        zones = [
            {"kind": "OB", "side": "long", "low": 100, "high": 110, "known_ms": 2},
            {"low": 90, "high": 95, "side": "long", "known_ms": 1},
            {"kind": "FVG", "side": "long", "low": 120, "high": 125, "known_ms": 3},
        ]
        self.assertEqual([z["known_ms"] for z in display_order_blocks(zones)], [2, 1])


if __name__ == "__main__":
    unittest.main()
