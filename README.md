# Kalshi Crypto Prediction Trader

Autonomous trading bot for Kalshi's crypto prediction markets — BTC, ETH, SOL, XRP.

Scans daily and hourly close-bucket markets, computes model-based probability edges, applies risk gates, and submits orders through a guarded executor.

## Features

- **Dual-pass scanning**: DAILY (20-360 min horizon) + HOURLY (10-60 min horizon)
- **Probability engine**: z-score model from multi-source spot prices + multi-timeframe candles
- **Multi-asset**: BTC (live-eligible), ETH/SOL/XRP (watchlist)
- **Risk-gated**: spread, volume, edge thresholds, regime detection, exposure caps, ladder guards
- **Emergency exits**: auto-sell on model collapse, vol spike, or risk cap breach
- **Profit-lock**: auto-exit hourly positions at configurable gain

## Architecture

| Component | File |
|---|---|
| Scanning engine | `btc_probability_engine.py` |
| Guarded executor | `kalshi_executor.py` |
| Entry script | `build_and_run_btc_entries.py` |
| Tests | `test_btc_probability_engine.py` |

## Quick Start

```bash
cd /c/Users/digim/kalshi-autopilot
python build_and_run_btc_entries.py --execute
```

- `AUTO_TRADE_ENABLED=false` + `DRY_RUN=true` = simulation mode (default)
- Set both for live trading
- All orders route through `kalshi_executor.py`

## Config

Copy `env.example` to `.env` and configure:

- Kalshi API credentials
- Risk thresholds (edge, spread, position size)
- Asset enable/disable flags
- Emergency exit toggles

## Ticker Patterns

| Asset | Pattern |
|---|---|
| BTC | `KXBTCD-YYMMMDDHH-T{strike}` |
| ETH | `KXETHD-YYMMMDDHH-T{strike}` |
| SOL | `KXSOLD-YYMMMDDHH-T{strike}` |
| XRP | `KXXRPD-YYMMMDDHH-T{strike}` |

Hourly vs daily is determined by close time (≤ 60 min = hourly), not by ticker prefix.

## License

Private — internal trading bot.
