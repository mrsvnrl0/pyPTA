"""Unavailable Perky snapshots and display-only zone selection."""
from dataclasses import asdict
from .core import DataError, finite
from .perky_smc import settings_from_rules


DISPLAY_ZONES_PER_SIDE = 4


def display_zones(zones, per_side=DISPLAY_ZONES_PER_SIDE, kinds=("OB", "FVG")):
    """Newest non-nested blocks and gaps for charts and tables.

    The strategy still evaluates every active zone; this only chooses which
    zones are distinct enough to render without visual pile-up.
    """
    selected = []
    for kind in kinds:
        for side in ("long", "short"):
            candidates = []
            for zone in zones or []:
                if not isinstance(zone, dict) or zone.get("side") != side:
                    continue
                # Older payloads omitted kind; callers treat those as order blocks.
                if zone.get("kind", "OB") != kind:
                    continue
                try:
                    low = finite(zone.get("low"), "zone low")
                    high = finite(zone.get("high"), "zone high")
                    known = finite(zone.get("known_ms"), "zone confirmation", 0)
                except DataError:
                    continue
                if low > high:
                    continue
                candidates.append((known, low, high, zone))
            candidates.sort(key=lambda item: item[0], reverse=True)
            kept = []
            for _, low, high, zone in candidates:
                if any(low >= seen_low - 1e-12 and high <= seen_high + 1e-12
                       for seen_low, seen_high in kept):
                    continue
                kept.append((low, high))
                selected.append(zone)
                if len(kept) >= per_side:
                    break
    return selected


def unavailable_smc(settings, now, error):
    config = settings_from_rules(settings)
    perky_settings = {"mode": "Filtered", **asdict(config)}
    return {"source": "pine_smc", "script_title": "Perky SMC Ultimate V5",
            "status": "unavailable", "error": error, "asof_ms": now,
            "last_closed_ms": None, "last_bar_ms": None, "interval_ms": None,
            "close": None, "regime": "neutral", "internal_bias": 0, "swing_high": None,
            "swing_low": None, "events": [], "liquidity": [], "zones": [],
            "alerts": {}, "unported_alerts": ["Equal Highs", "Equal Lows", "Bullish Swing OB Breakout",
                                              "Bearish Swing OB Breakout"],
            "quality": {}, "structure_quality": {}, "signal": None,
            "signals": [], "qualified_signals": [], "settings": perky_settings,
            "perky": {"source": "perky_smc_v5", "script_title": "Perky SMC Ultimate V5",
                      "status": "unavailable", "error": error, "asof_ms": now,
                      "last_closed_ms": None, "last_bar_ms": None, "interval_ms": None,
                      "close": None, "regime": "neutral", "internal_bias": 0, "events": [],
                      "signal": None, "signals": [], "qualified_signals": [],
                      "settings": perky_settings}}


def display_order_blocks(zones, per_side=DISPLAY_ZONES_PER_SIDE):
    """Order blocks only, for views that label every shaded zone as a block."""
    return display_zones(zones, per_side=per_side, kinds=("OB",))


__all__ = ["unavailable_smc", "display_zones", "display_order_blocks", "DISPLAY_ZONES_PER_SIDE"]
