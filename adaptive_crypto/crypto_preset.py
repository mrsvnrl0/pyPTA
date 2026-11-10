"""Balanced cryptocurrency SMC input preset (source-derived, not backtested).

This centralizes the app-level ``Rules`` overrides for a 1H setup with 4H
advisory reachability context. Values that correspond to published Pine source
inputs are explicit overrides; values hardcoded in the Pine source
(``internal_len`` and ``cooldown_bars``) are intentionally not overridden so the
app never claims a TradingView-incompatible control surface.
"""
from __future__ import annotations

from types import MappingProxyType


# Immutable mapping used by Rules defaults, the example settings file and the
# active configuration writer. This is a heuristic starting point, not an
# optimized or backtested profitability claim.
CRYPTO_PRESET = MappingProxyType({
    "smc_setup_minutes": 60,
    "smc_reach_bias_minutes": 240,
    "smc_reachability_mode": "advisory",
    "perky_sweep_len": 7,
    "perky_min_score": 5,
    "perky_score_killzone": False,
    "perky_require_smc_bias": True,
    "perky_ema_filter": True,
    "perky_rsi_filter": True,
    "perky_structure_sl_buffer_atr": 0.5,
    "perky_stop_atr_mult": 1.5,
})


def preset_dict():
    """Return a plain mutable copy for config writers and document rendering."""
    return dict(CRYPTO_PRESET)


__all__ = ["CRYPTO_PRESET", "preset_dict"]
