"""Read-only presentation of the saved neural paper ledger."""
import copy
from .core import DataError, finite
from .currency_conversion import identity_fx, validate_fx
from .position_options import paper_key
from .neural_ledger import effective_exit_mode


EXIT_MODE_LABELS = {
    "stop_tp3_parente": "Parente SELL and recorded stop",
    "choch_bos": "SMC CHoCH/BOS reversal and recorded stop",
    "parente_only": "Parente SELL only",
}


def _estimate_net_usd(trade, mark, fx):
    """Hypothetical USD net liquidation at the current unslipped bid, matching close_trade economics."""
    fee_rate = finite(trade["fee_rate"], "fee rate", 0)
    slippage = finite(trade["slippage_rate"], "slippage", 0)
    if not fee_rate < .05 or not slippage < .05:
        raise DataError("Invalid recorded trading costs")
    quantity = finite(trade["quantity"], "quantity", 1e-15)
    collateral = finite(trade["collateral"], "collateral", 0)
    entry_fee = finite(trade["entry_fee"], "entry fee", 0)
    if not collateral + entry_fee > 0:
        raise DataError("Invalid entry cost basis")
    sell_rate = finite(fx["sell_rate"], "sell rate", 1e-300)
    fill = mark * (1 - slippage)
    proceeds = fill * quantity * sell_rate
    exit_fee = fill * quantity * fee_rate * sell_rate
    return finite(proceeds - collateral - entry_fee - exit_fee, "estimated P/L")


def paper_records(runtime):
    preferences = runtime.positions.snapshot().get("paper_alert_preferences", {})
    document = runtime.store.snapshot()
    default_mode = getattr(getattr(runtime, "rules", None), "paper_exit_mode", "stop_tp3_parente")
    trades = []
    for asset, record in document.get("assets", {}).items():
        for saved in record.get("trades", []):
            trade = copy.deepcopy(saved)
            trade["exit_mode"] = effective_exit_mode(saved, default_mode)
            trade["exit_mode_label"] = EXIT_MODE_LABELS.get(trade["exit_mode"], trade["exit_mode"])
            trade.update(asset=asset, model="NN", model_active=True,
                         account_currency=document["account_currency"], quote_currency=saved["symbol"].split("/")[-1],
                         symbol=saved.get("symbol") or record.get("symbol")
                         or runtime.assets.get(asset, {}).get("symbol", asset+'/USDC'),
                         side=saved.get("side", "long"), paper_key=paper_key("neural", saved['id']))
            if trade["status"] == "active" and hasattr(runtime, "market"):
                from .core import Rules
                from .take_profit_alerts import fresh_quote
                from .smc_reachability import assess_target
                import time
                now = int(time.time()*1000)
                market = runtime.market.get(asset, {})
                data = getattr(runtime, "data", {}).get(asset, {}) or {}
                quote = None
                conversion = None
                for source in (market, data):
                    if source.get("symbol") != trade["symbol"]:
                        continue
                    errors = source.get("errors")
                    if isinstance(errors, dict) and (errors.get("clock") or errors.get("quote")):
                        continue
                    candidate = fresh_quote(source.get("quote"), now)
                    if candidate is None:
                        continue
                    if candidate.get("symbol") and candidate["symbol"] != trade["symbol"]:
                        continue
                    quote = candidate
                    conversion = source.get("account_conversion")
                    break
                mark = quote["bid" if trade["side"] == "long" else "ask"] if quote else None
                trade["mark_price"] = mark
                trade["mark_source"] = ("Live bid" if trade["side"] == "long" else "Live ask") if mark is not None else None
                trade["estimated_net_usd"] = None
                trade["estimated_net_usd_pct"] = None
                trade["unrealized_label"] = "Waiting for current price"
                if mark is not None:
                    quote_currency = trade["symbol"].split("/")[-1]
                    current_fx = None
                    try:
                        if quote_currency == "USD":
                            current_fx = identity_fx("USD", now)
                        else:
                            current_fx = validate_fx(conversion, quote_currency, now, "USD")
                    except DataError:
                        current_fx = None
                    if current_fx is None:
                        trade["unrealized_label"] = "Waiting for USD conversion"
                    else:
                        try:
                            trade["estimated_net_usd"] = _estimate_net_usd(trade, mark, current_fx)
                            basis = finite(trade["collateral"], "collateral", 0) + finite(trade["entry_fee"], "entry fee", 0)
                            trade["estimated_net_usd_pct"] = finite(trade["estimated_net_usd"] / basis * 100., "estimated P/L %")
                            trade["unrealized_label"] = "Unrealized · estimated exit costs"
                        except DataError:
                            trade["estimated_net_usd"] = None
                            trade["estimated_net_usd_pct"] = None
                            trade["unrealized_label"] = "P/L unavailable"
                if trade.get("target") is not None:
                    trade["target_reachability"] = assess_target(market.get("reachability_context"),
                        mark, trade["target"], trade["side"], getattr(runtime, "rules", Rules()), now, trade["symbol"])
            trade.update(preferences.get(trade["paper_key"], {}))
            trades.append(trade)
    trades.sort(key=lambda t: t.get("closed_ms", t.get("opened_ms", 0)), reverse=True)
    return {"active": [t for t in trades if t["status"] == "active"],
            "closed": [t for t in trades if t["status"] != "active"], "errors": []}
