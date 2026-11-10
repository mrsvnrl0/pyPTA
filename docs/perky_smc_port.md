# Perky SMC Ultimate: source and Python strategy port

- TradingView link supplied: <https://www.tradingview.com/script/nqauG2wM-Perky-SMC-Ultimate-V3/>.
- The public source currently served at that link identifies itself as **Perky SMC Ultimate V5**, original script version 3.0, by **Perkytradess / Peak Ventures**.
- Published Pine source: [`scripts/pine/perky_smc_ultimate_v5.pine`](../scripts/pine/perky_smc_ultimate_v5.pine), retained with its Mozilla Public License 2.0 header and attribution.
- Python strategy: `adaptive_crypto/perky_smc.py`; it produces the completed-candle structure snapshot used by the chart, guide, position context and reachability assessment.
- Entry planning: `adaptive_crypto/pine_guidance.py` uses the Perky output for current long/short signals, score gates, stop, TP1, TP2 and TP3.
- `/api/smc-script` downloads the saved Perky source.

## Strategy behavior ported

The Python engine implements the published **Filtered** rules. The application uses the balanced crypto inputs listed below; the following list describes the unchanged published reference defaults. Supported inputs can be changed in Settings → Perky SMC strategy:

- Five-bar wick pivots and the default **Only Wicks** sweep mode.
- Five-bar internal and 50-bar swing structure pivots; internal bullish/bearish CHoCH events can qualify entries.
- Momentum marks after two opposite-colour candles. These are indicator signals, without a trade bracket.
- Ten score points: +2 sweep, then +1 each for last same-direction CHoCH, directional FVG, directional internal order block, London/New York kill zone, EMA alignment, non-exhausted RSI, at least two aligned dashboard timeframes, and volume above its 20-bar average.
- Minimum score 4; Filtered mode gates the entry types and applies a 25-bar cooldown, with expansion re-entry allowed from bar five.
- Structure stop using the latest swing anchor and 0.25 ATR buffer, clamped between 0.15 and 3 ATR from the Pine signal reference. ATR stops are also selectable.
- TP1, TP2 and TP3 use the nearest directional FVG, opposing internal order block and latest swing (with the source ATR fallbacks), sorted in the trade direction.

The plan stores the Pine signal reference separately from the live bid/ask execution reference. The guide only exposes a current plan when the source bar is completed, its signal passes the score/cooldown gates, a fresh quote follows the signal, the quote remains inside the bracket and the configured spread and optional reachability requirements pass. TP3 is the full paper exit; TP1 and TP2 are preserved as intermediate targets. No exchange orders are sent.

## Scope and limitations

The saved Pine file is the publisher's source copy. The Python module is a causal strategy port, not an execution of Pine Script and not a TradingView golden-data parity certification. The chart includes the source's timeframe-dependent EMA lines and golden/death cross labels, with the source's 20-bar minimum spacing default exposed in Settings.

### Alert conditions

The snapshot exposes an `alerts` map keyed by the Pine `alertcondition` titles for the latest completed candle. Twenty-six of the thirty conditions are computed: internal and swing BOS/CHoCH, internal OB breakouts, bullish/bearish FVG formation, sweep/CHoCH/momentum CALL and PUT entries, the indicator's Exit Long/Exit Short flags, golden/death cross, RSI overbought/oversold entry, and full bullish/bearish alignment. Golden/death cross and full alignment are also emitted through the paper/notification outbox with one event per candle. The four conditions listed in `unported_alerts` (equal highs/lows and swing OB breakouts) are not implemented.

The paper exit strategy is configurable in Settings. `Stop, TP3 and Parente SELL` is the default; `Stop, TP3 and CHoCH/BOS reversal` closes a long paper trade when the indicator's Exit Long flag fires instead of a Parente SELL; `Parente SELL only` disables stop, TP3 and CHoCH/BOS exits.

The chart does not reproduce the remaining Pine drawing layer: swing points and strong/weak highs/lows, premium/discount/equilibrium zones, equal high/low lines, the multi-timeframe dashboard table, the RSI pane, sweep area boxes, entry signal cards, right-edge MTF levels, or the watermark. Momentum triangles are rendered as informational marks. Order-block and FVG bookkeeping is implemented from the default source behavior. The four dashboard EMA biases come from independent selected-pair feeds (`15m`, `1h` and `4h` requested alongside the chart, with daily derived from six complete UTC `4h` bars), not from aggregating the chart's own bars. Each frame requires completed bars at the latest UTC boundary for its timeframe; a missing or stale frame is omitted rather than forward-filled or fabricated. The default HTF agreement gate is zero, while available HTF alignment can still contribute one score point.

The supported calculation subset is Only Wicks sweeps, Filtered quality, same-timeframe FVGs, and the default RSI and order-block rules. Sweep retests, Legacy/Strict quality modes, configurable RSI thresholds, alternate FVG timeframes and all optional order-block modes are not fully ported. The source remains the reference for future additions; unsupported behavior is not replaced with invented trade levels.

The Python feed excludes forming candles and rejects gaps rather than filling them. The Perky strategy snapshot is the sole SMC structure source for new entries, position context, liquidity display and optional reachability evidence. See [the price guide](SMC_PRICE_GUIDE.md).

The original source is governed by MPL-2.0. Preserve its copyright and license header when redistributing the saved Pine source.

## Applied crypto preset

The dashboard `Rules` defaults apply a source-derived "balanced crypto" preset, while `PerkySettings` in `adaptive_crypto/perky_smc.py` keeps the published Filtered defaults. The preset is a heuristic starting point for a 1H setup with 4H advisory reachability; it is not a backtested optimization or a profitability claim.

| Field | Previous app default | Applied preset |
| --- | --- | --- |
| `smc_setup_minutes` | 30 | 60 (1H) |
| `smc_reach_bias_minutes` | 1440 | 240 (4H) |
| `smc_reachability_mode` | off | advisory |
| `perky_sweep_len` | 5 | 7 |
| `perky_min_score` | 4 | 5 |
| `perky_score_killzone` | true | false |
| `perky_require_smc_bias` | false | true |
| `perky_ema_filter` | false | true |
| `perky_rsi_filter` | false | true |
| `perky_structure_sl_buffer_atr` | 0.25 | 0.5 |
| `perky_stop_atr_mult` | 0.5 | 1.5 |

Pine inherits the TradingView chart timeframe. The previous 30-minute chart and daily/off reachability defaults were application settings, not fixed Pine inputs.

`perky_internal_len` (5) and `perky_cooldown_bars` (25) are hardcoded in the published Pine source and are intentionally not overridden by this preset. On a 1H chart the 25-bar cooldown is nominally 25 hours, with the source's five-bar expansion re-entry exception; it is not an absolute wall-clock minimum. Disabling the London/New York score bonus leaves up to nine enabled score points, without score renormalization; the kill-zone-only restriction remains off. The 4H context is advisory reachability plus the trained Parente 4H classification; no new hard multi-timeframe entry gate is added. Structure stops use the 0.5 ATR buffer. The 1.5 ATR distance is used only if ATR stop calculation is selected instead of Structure.

Momentum remains a marker and alert condition only, without a structural bracket or an automatic paper entry. The four-timeframe full-alignment condition requires all four independent dashboard frames. Multi-timeframe context uses completed-bar EMA20/50 bias seeded from the available history; it does not reproduce developing real-time Pine `request.security` values or establish golden-data parity.

The numeric inputs are an engineering preset for paper testing. Research documents recurring variation in cryptocurrency volatility and volume, but does not establish these thresholds as optimal: [Hansen, Kim and Kimbrough](https://arxiv.org/abs/2109.12142). ATR provides a volatility measure for adapting distances to the selected market and timeframe: [Kraken's volatility guide](https://www.kraken.com/learn/crypto-market-volatility).
