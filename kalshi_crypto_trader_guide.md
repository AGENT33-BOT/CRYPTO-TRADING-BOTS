# Kalshi Crypto Prediction Trader

## How It Works — Complete Technical Guide

---

## 1. Overview

The Kalshi Crypto Prediction Trader is an **autonomous trading bot** that scans, analyzes, and trades binary prediction markets on [Kalshi](https://kalshi.com) for four cryptocurrencies:

| Asset | Market Pattern | What It Predicts |
|---|---|---|
| **BTC** | `KXBTCD-YYMMMDDHH-T{strike}` | "Will BTC close above $X at HH:00 ET?" |
| **ETH** | `KXETHD-YYMMMDDHH-T{strike}` | "Will ETH close above $X at HH:00 ET?" |
| **SOL** | `KXSOLD-YYMMMDDHH-T{strike}` | "Will SOL close above $X at HH:00 ET?" |
| **XRP** | `KXXRPD-YYMMMDDHH-T{strike}` | "Will XRP close above $X at HH:00 ET?" |

Each market is a **YES/NO binary contract** at a specific price strike. You buy YES if you think the asset will be above the strike at close, or NO if below.

---

## 2. The Trading Pipeline

### High-Level Flow

~~~mermaid
flowchart TD
    A[MARKET DISCOVERY] --> B[SPOT PRICE CONSENSUS]
    B --> C[CANDLE ANALYSIS]
    C --> D[PROBABILITY MODEL z-score]
    D --> E[RISK GATES - 8 checks]
    E --> F[DECISION TICKET]
    F --> G[GUARDED EXECUTOR]
    G --> H[(EMERGENCY EXIT MONITORING)]
~~~

### Step-by-Step

1. **Market Discovery** — Fetch all Kalshi markets for each asset. Parse ticker into asset, strike, close time. Classify as DAILY or HOURLY based on time to close.

2. **Spot Price Consensus** — Fetch from 4 exchanges (Coinbase, Kraken, Binance, Bitstamp). Take the median. Reject if sources disagree > 25 bps.

3. **Candle Analysis** — DAILY uses 5m/15m/60m candles. HOURLY uses 30s/1m/3m candles. Computes volatility, momentum, regime.

4. **Probability Model** — z-score = (strike - price) / (price x volatility). model_prob = CDF(z-score). Edge = model_prob - market_price.

5. **Risk Gates** — Edge threshold, spread, volume, regime, ladder guard, exposure caps — every check must pass.

6. **Decision Ticket** — JSON with full context routed through the guarded executor.

7. **Execution** — Dry-run or live. Limit order at ask price. Continuous emergency exit monitoring.

---

## 3. Core Components

### 3.1 Dual-Pass Engine

Every scan runs **two passes** per asset:

| Pass | Time Window | Candles | Edge Threshold | Volume Min |
|---|---|---|---|---|
| DAILY | 20-360 min to close | 5m / 15m / 60m | 6-12% (by asset) | $2K-$5K |
| HOURLY | 10-60 min to close | 30s / 1m / 3m | 5-12% (tighter) | Same |

### 3.2 Multi-Source Spot Consensus

The bot fetches prices from **4 independent exchanges** and takes the median:

```
Coinbase API --> |
Kraken API   --> |--> Median = Consensus Price
Binance API  --> |
Bitstamp API --> |
```

- **Fewer than 2 valid sources** → skip all trades
- **Disagreement > 25 bps** → flag (stale data protection)
- Protects against flash crashes on one exchange or API outages

### 3.3 Probability Model (z-score)

The core formula:

```
volatility_adj = realized_vol_per_min x sqrt(minutes_to_close)
expected_move = current_price x volatility_adj x regime_multiplier
z_score = (strike_price - current_price) / expected_move
model_probability = CDF(z_score)
```

Where CDF is the standard normal cumulative distribution function:

```
CDF(x) = 0.5 x (1 + erf(x / sqrt(2)))
```

**Regime multipliers:**
- `violent` → 1.6x (prices can swing wildly)
- `uptrend / downtrend / mixed` → 1.25x
- `ranging` → 1.0x (stable)

### 3.4 Edge & EV

```
edge = model_probability - market_price (as cents / 100)
ev_per_contract = (yes_payout x model_prob) - ask_price
```

**Example:** BTC at $75,805. Market asks 12 cent for NO at $75,899.99. Model says 43.6% probability. Edge = 43.6% - 12% = **+31.6% EV**. That's a strong bet.

### 3.5 Regime Classification

| Regime | Detection | Action |
|---|---|---|
| **ranging** | Tight range, low vol | Trade normally |
| **uptrend** | Momentum > threshold | Favor NO bets (prices rising) |
| **downtrend** | Momentum < -threshold | Favor YES bets |
| **violent** | Vol spike or wide range | **Skip** |
| **mixed** | Moderate movement | Proceed with caution |

---

## 4. Risk Management

### 4.1 Position Sizing (Three Tiers)

| Tier | Criteria | Max Size |
|---|---|---|
| **Standard** | Basic edge/spread/volume pass | $20 BTC, $10 ETH |
| **Mid-score** | Edge >= 50% + spread <= 5 cent | <=$12 |
| **Elite** | Edge >= 80% + spread <= 3 cent | <=$25 |

### 4.2 Exposure Caps

| Constraint | Limit |
|---|---|
| Max total crypto exposure | $35 (sum of all open positions) |
| Max open positions | 3 total |
| Max per asset | 1 concurrently |
| Max hourly positions | 3 total, 1 per asset/hr |
| Max daily loss | $8 |

### 4.3 Same-Bucket Guard

Prevents **ladder risk** — placing correlated bets in the same close-hour bucket. For example, betting "NO at $75,899.99" and "YES at $75,499.99" both closing at 07:00 ET is prohibited because a middle price would kill both.

### 4.4 Emergency Exit

Auto-sells positions on any of:
- **Model collapse** — edge drops below -10%
- **Vol spike** — volatility exceeds 2.5x baseline
- **Risk cap breach** — exposure > 1.5x maximum

Uses limit sell at bid - 1 cent. Skips if no bid or spread > 10 cents.

### 4.5 Hourly Profit-Lock

Auto-exits hourly positions at +15 cent gain (configurable). Captures quick profits on short-duration markets.

### 4.6 Stale Order Cancel

Hourly orders unfilled after **2 minutes** are canceled. Prevents missed opportunities on fast-moving markets.

---

## 5. Guarded Executor

All orders route through `kalshi_executor.py` — the final safety layer:

```
AUTO_TRADE_ENABLED = false   # Must be true to send real orders
DRY_RUN = true               # Must be false to send real orders
MAX_ORDER_COST_USD = 20      # Hard cap — executor rejects above this
USE_LIMIT_ORDERS_ONLY = true # No market orders
```

Every ticket validated against:
- **Cost cap** — rejects over MAX_ORDER_COST_USD
- **Category** — only `crypto` allowed
- **Order type** — limit orders only
- **Age** — tickets older than 15 min are stale-rejected

---

## 6. Hourly Trading (Special Case)

### 6.1 Key Differences

| Feature | DAILY | HOURLY |
|---|---|---|
| Close window | 20-360 min | 10-60 min |
| Candles | 5m/15m/60m | 30s/1m/3m |
| Preferred window | N/A | 15-45 min |
| Stale cancel | 20 min | 2 min |
| Profit-lock | Off | On (+15 cent) |
| Violent detection | Standard | Tighter thresholds |

### 6.2 Market Discovery

Hourly and daily share the **same ticker prefix**. A market at `KXBTCD-26MAY2707-T75999.99` is hourly if closing in 30 min, daily if closing in 90 min. Classification is based on **time to close**, not ticker.

### 6.3 Watchlist vs Live

| Asset | Hourly |
|---|---|
| BTC | Live eligible (can enter positions) |
| ETH | Watchlist only (track, no entry) |
| SOL | Watchlist only |
| XRP | Watchlist only |

Controlled by `HOURLY_LIVE_ELIGIBLE_ASSETS=BTC` in .env.

---

## 7. Output Format

```
[ROBOT] Crypto Scanner | Assets: BTC, ETH, SOL, XRP | Live: BTC

[Summary]
   BTC: $75,805.17 - daily:ranging 0q - hourly:- 2q / 318mkt

[DAILY] BTC KXBTCD-26MAY2708-T75699.99 NO @ 17c x 10 = +$8.30
   edge: 18.2% - ev: 18.2% - z: -0.28 - spread: 1c - vol: +$49,320

[HOURLY] BTC KXBTCD-26MAY2707-T75999.99 YES @ 12c x 87 = +$10.44
   edge: 31.6% - ev: 31.6% - spread: 1c - model: 43.6% - market: 12.0%

[Rejected] KXBTCD-26MAY2708-T76499.99 NO - edge 4.2% < 6.0%
```

---

## 8. Architecture Diagram

```
                     CRON SCHEDULER (every 5 min)
                              |
                              v
                   build_and_run_btc_entries.py
                              |
                    btc_probability_engine.py
                              |
        +---------------------+---------------------+
        |                     |                     |
        v                     v                     v
  1. Fetch Markets     2. Spot Consensus     3. Fetch Candles
        |                     |                     |
        +----------+----------+---------------------+
                   |
                   v
          For Each Candidate Market:
        +-----------------------------+
        | z-score -> model prob       |
        | edge = model - market       |
        | Risk gates (8 checks)       |
        | Build decision ticket       |
        +-----------------------------+
                   |
                   v
             Decision Tickets (JSON)
                   |
                   v
            Kalshi Executor
        +-----------------------+
        | Cost cap valid        |
        | Category valid        |
        | Order type valid      |
        | Not stale             |
        | DRY_RUN? -> simulate  |
        | Live? -> place order  |
        +-----------------------+
                   |
                   v
         Emergency Exit (every tick)
        +-----------------------+
        | Model collapse? sell  |
        | Vol spike? sell       |
        | Risk breach? sell     |
        | Profit-lock? sell     |
        +-----------------------+
```

---

## 9. Security & Safety Layers

| Layer | Protection |
|---|---|
| Multi-source spot | Cant be fooled by one exchange |
| Regime detection | Wont trade violent markets |
| Edge threshold | Only bets with statistical edge |
| Exposure caps | No over-concentration |
| Same-bucket guard | No correlated ladder bets |
| Guarded executor | 2-key auth (AUTO_TRADE + DRY_RUN) |
| Emergency exit | Auto-exit on model failure |
| Stale cancel | No stuck hourly orders |

---

## 10. Config Quick Reference

Key .env variables:

- **Auth:** `KALSHI_PROD_API_KEY_ID`, `KALSHI_PROD_PRIVATE_KEY_PATH`
- **Safety:** `AUTO_TRADE_ENABLED=false`, `DRY_RUN=true`, `MAX_ORDER_COST_USD=20`
- **Per-asset:** `BTC_MIN_EDGE=0.06`, `ETH_MAX_ORDER_COST=10`
- **Hourly:** `HOURLY_MIN_EDGE=0.05`, `HOURLY_PROFIT_LOCK_GAIN_CENTS=15`
- **Emergency:** `ENABLE_EMERGENCY_EXIT=true`, `MODEL_COLLAPSE_EXIT_THRESHOLD=-0.10`

### Run Commands

```bash
cd /c/Users/digim/kalshi-autopilot
python build_and_run_btc_entries.py --execute   # Full scan + tickets
python btc_probability_engine.py                # Scan only
python test_btc_probability_engine.py           # 33 tests
```

---

*Built with Python. Connects to Coinbase, Kraken, Binance, Bitstamp APIs for price data and Kalshi API for market execution.*
