"""Perky SMC paper trades for assets the Parente network does not cover.

FOREX and stock assets have no Parente reading, so a qualified long Perky SMC
plan is the whole entry decision. The trade lives in the same USD paper ledger
as the crypto trades, with entry origin ``smc_only`` and no model fields. It
closes at its recorded stop or full target, or on a Perky CHoCH/BOS reversal
when that exit strategy is selected; a Parente SELL never applies to it.
"""
from __future__ import annotations

import copy

from . import market_calendar
from .core import DataError, M5, finite, safe_error, validate_candles
from .neural_ledger import _account_fx, close_trade, open_smc_trade
from .take_profit_alerts import fresh_quote


def evaluate_smc_only(engine, name, quote, low, now, errors=None, *, smc_market=None,
                      fx_quote=None, rules=None, market_state=None, paused=False):
    """Monitor open SMC-only trades and open a new one from a qualified plan."""
    rules = rules if rules is not None else engine.rules
    errors = dict(errors or {})
    observed_quote = quote
    quote = fresh_quote(quote, now) if "clock" not in errors else None
    display_quote = dict(quote) if quote else None
    if display_quote is not None:
        try:
            display_quote["last"] = finite(observed_quote.get("last"), "last trade", 1e-15)
        except (DataError, AttributeError, TypeError):
            display_quote["last"] = (display_quote["bid"] + display_quote["ask"]) / 2
    symbol = engine.assets[name]["symbol"]
    row = {"name": name, "symbol": symbol, "asof_ms": now, "quote": display_quote, "errors": errors,
           "neural": {"status": "NOT_APPLICABLE", "signal": None, "error": None, "applicable": False}}
    valid_low = []
    if "clock" not in errors:
        try:
            valid_low = validate_candles(low, M5, now, fresh=True)
            if valid_low[-1].t != market_calendar.latest_start(now, M5):
                raise DataError("Latest completed stop/target-monitoring candle is missing")
        except (DataError, TypeError, AttributeError) as exc:
            valid_low = []
            errors["stop_history"] = safe_error(exc)
    sessioned = market_calendar.sessioned()

    def update(document):
        record = document["assets"][name]
        try:
            fx = _account_fx(symbol, fx_quote, now)
        except DataError as exc:
            errors["paper_fx"] = errors.get("paper_fx") or safe_error(exc)
            record["last_result"] = "Waiting for a fresh USD conversion: " + errors["paper_fx"]
            return
        for trade in record["trades"]:
            # Every active trade on this asset is monitored here, including one opened
            # while the pair was still configured as crypto.
            if trade["status"] != "active":
                continue
            stop, target = trade.get("stop"), trade.get("target")
            if not valid_low and not sessioned:
                trade["tracking_gap"] = True
            for bar in valid_low:
                if bar.end <= trade["last_bar_end"] or bar.t < trade["opened_ms"]:
                    continue
                trade["last_bar_end"] = bar.end
                # OHLC cannot reveal the path when both levels touch: the stop wins.
                # A session that opens beyond the stop fills at that open.
                if stop is not None and bar.l <= stop:
                    close_trade(document, trade, min(stop, bar.o), now, "stop", fx=fx,
                                price_ms=bar.end + 1, price_source="completed_bar_trigger")
                    break
                if target is not None and bar.h >= target:
                    close_trade(document, trade, target, now, "target", fx=fx,
                                price_ms=bar.end + 1, price_source="completed_bar_trigger")
                    break
            if trade["status"] == "active" and quote and market_state != "closed":
                if stop is not None and quote["bid"] <= stop:
                    close_trade(document, trade, quote["bid"], now, "stop", fx=fx)
                elif target is not None and quote["bid"] >= target:
                    close_trade(document, trade, quote["bid"], now, "target", fx=fx)
        pine = (smc_market or {}).get("pine_structure") or {}
        if (rules.paper_exit_mode == "choch_bos" and (pine.get("alerts") or {}).get("Exit Long")
                and quote and market_state != "closed"):
            for trade in record["trades"]:
                if trade["status"] == "active":
                    close_trade(document, trade, quote["bid"], now, "choch_bos", fx=fx)
                    record["last_result"] = "Exited on SMC CHoCH/BOS reversal"
        if paused:
            return
        if market_state == "closed":
            record["last_result"] = "Market closed; waiting for the next session"
            return
        if not quote:
            record["last_result"] = "Waiting for a fresh price"
            return
        if not valid_low or "stop_history" in errors:
            record["last_result"] = "Waiting for completed stop/target-monitoring history"
            return
        if (quote["ask"] / quote["bid"] - 1) * 10000 > rules.max_spread_bps:
            record["last_result"] = "Spread exceeds maximum"
            return
        try:
            plan = engine._qualified_plan(smc_market, quote, now, rules.smc_min_exit_distance_pct, rules)
            trade = open_smc_trade(document, name, plan, quote, rules, now, fx=fx)
            record["last_result"] = "Perky SMC entry opened (no Parente confirmation for this asset class)"
            row["neural"]["entry_plan"] = copy.deepcopy(trade["smc_entry_plan"])
        except (DataError, KeyError, TypeError) as exc:
            record["last_result"] = str(exc)

    engine.store.transaction(update)
    record = engine.store.snapshot()["assets"][name]
    active = copy.deepcopy([t for t in record["trades"] if t["status"] == "active"])
    row["neural"].update(result=record["last_result"], trades=active,
                         trade=active[0] if active else None, active_count=len(active))
    row["paper_status"] = ("ACTIVE PAPER TRADE" if len(active) == 1 else
                           f"{len(active)} ACTIVE PAPER TRADES" if active else "WAITING")
    return row


__all__ = ["evaluate_smc_only"]
