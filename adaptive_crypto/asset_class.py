"""Per-asset market class: decides the data source and which engines apply.

``crypto`` is the default and keeps every existing behaviour. ``forex`` and
``stock`` run the Perky SMC strategy only: the Parente network and Deribit
options GEX are cryptocurrency inputs and are never evaluated for them.
"""
from __future__ import annotations

from dataclasses import replace

from .core import DataError

CRYPTO, FOREX, STOCK = "crypto", "forex", "stock"
ASSET_CLASSES = (CRYPTO, FOREX, STOCK)
LABELS = {CRYPTO: "Crypto", FOREX: "FOREX", STOCK: "Stock"}

NOT_APPLICABLE_NN = "Parente 5/2 covers cryptocurrency only; this asset runs Perky SMC alone"
NOT_APPLICABLE_GEX = "Deribit options GEX covers cryptocurrency only"


def validate_asset_class(value):
    if value is None:
        return CRYPTO
    if not isinstance(value, str) or value not in ASSET_CLASSES:
        raise DataError("Asset class must be crypto, forex or stock")
    return value


def asset_class(cfg):
    return validate_asset_class((cfg or {}).get("asset_class"))


def uses_nn(cfg):
    return asset_class(cfg) == CRYPTO


def uses_gex(cfg):
    return asset_class(cfg) == CRYPTO


def rules_for(rules, cfg):
    """SMC rules as seen by one asset. Crypto receives the object unchanged."""
    kind = asset_class(cfg)
    if kind == CRYPTO:
        return rules
    changes = {"smc_gex_targets": False,
               "fee_rate": getattr(rules, kind + "_fee_rate"),
               "slippage_rate": getattr(rules, kind + "_slippage_rate"),
               "smc_min_exit_distance_pct": getattr(rules, kind + "_min_exit_distance_pct")}
    # Daily bias is built from six 4H candles per UTC day, which a session market
    # never has; 4H bias is the highest context available for these assets.
    if rules.smc_reach_bias_minutes == 1440 and rules.smc_setup_minutes < 240:
        changes["smc_reach_bias_minutes"] = 240
    if kind == FOREX:
        # Spot FOREX has no consolidated volume; the vendor reports zero.
        changes["perky_score_volume"] = False
    return replace(rules, **changes)


def not_applicable_reading(now):
    return {"signal": None, "error": None, "applicable": False, "status": "NOT_APPLICABLE",
            "note": NOT_APPLICABLE_NN, "expires_ms": now, "model_id": None,
            "input_source": None, "latest_4h_ms": None, "latest_decision_ms": None}


__all__ = ["ASSET_CLASSES", "CRYPTO", "FOREX", "STOCK", "LABELS", "NOT_APPLICABLE_GEX",
           "NOT_APPLICABLE_NN", "asset_class", "not_applicable_reading", "rules_for",
           "uses_gex", "uses_nn", "validate_asset_class"]
