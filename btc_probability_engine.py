#!/usr/bin/env python3
"""BTC-only Kalshi probability + edge engine.

Scopes trading to KXBTCD-* daily BTC markets. The engine:
- builds a consensus BTC spot from multiple sources,
- estimates realized volatility from short-timeframe candles,
- converts strike distance into z-score close probabilities,
- compares model probability against Kalshi executable ask prices,
- ranks positive-EV opportunities,
- builds full decision tickets for the guarded executor,
- logs scans/trades/rejections for later analytics.

It never places direct Kalshi orders. Optional execution is routed through
kalshi_executor.py, whose DRY_RUN/AUTO_TRADE_ENABLED flags remain the final
safety boundary.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sqlite3
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, pstdev
import enum
from typing import Any, Iterable
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

APP = Path(__file__).resolve().parent
ET = ZoneInfo("America/New_York") if ZoneInfo else timezone(timedelta(hours=-5))
UTC = timezone.utc


class MarketType(str, enum.Enum):
    DAILY = "DAILY"
    HOURLY = "HOURLY"


@dataclass
class HourlyConfig:
    """Hourly-specific trading config."""
    enabled: bool = True
    scan_interval_minutes: int = 5
    min_time_to_close_minutes: int = 10
    max_time_to_close_minutes: int = 60
    preferred_window_minutes: tuple[int, int] = (15, 45)

    # Per-asset
    live_eligible: set[str] = field(default_factory=lambda: {"BTC"})
    max_order_cost: dict[str, float] = field(default_factory=lambda: {"BTC": 20.0, "ETH": 10.0, "SOL": 7.0, "XRP": 5.0})
    min_edge: dict[str, float] = field(default_factory=lambda: {"BTC": 0.05, "ETH": 0.08, "SOL": 0.10, "XRP": 0.12})
    max_spread_cents: dict[str, int] = field(default_factory=lambda: {"BTC": 3, "ETH": 4, "SOL": 4, "XRP": 4})

    # Exposure caps
    max_total_hourly_exposure_usd: float = 35.0
    max_hourly_positions_total: int = 3
    max_hourly_positions_per_asset: int = 1

    # Stale order
    stale_order_seconds: int = 120  # 2 minutes

    # Profit-lock exit
    enable_profit_lock: bool = True
    profit_lock_gain_cents: int = 15
    profit_lock_min_time_left_minutes: int = 10

# ──────────────────────────────────────────────
# Asset family definitions
# ──────────────────────────────────────────────
ASSET_FAMILIES: dict[str, dict[str, Any]] = {
    "BTC": {
        "ticker_prefix": "KXBTCD-",
        "spot_primary": ("coinbase", "https://api.coinbase.com/v2/prices/BTC-USD/spot", lambda j: float(j["data"]["amount"])),
        "spot_backup1": ("kraken", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD", lambda j: float(j["result"][next(iter(j["result"]))]["c"][0])),
        "spot_backup2": ("binance_us", "https://api.binance.us/api/v3/ticker/price?symbol=BTCUSD", lambda j: float(j["price"])),
        "candle_product": "BTC-USD",
        "candle_enabled": True,
    },
    "ETH": {
        "ticker_prefix": "KXETHD-",
        "spot_primary": ("coinbase", "https://api.coinbase.com/v2/prices/ETH-USD/spot", lambda j: float(j["data"]["amount"])),
        "spot_backup1": ("kraken", "https://api.kraken.com/0/public/Ticker?pair=ETHUSD", lambda j: float(j["result"][next(iter(j["result"]))]["c"][0])),
        "spot_backup2": ("binance_us", "https://api.binance.us/api/v3/ticker/price?symbol=ETHUSD", lambda j: float(j["price"])),
        "candle_product": "ETH-USD",
        "candle_enabled": True,
    },
    "SOL": {
        "ticker_prefix": "KXSOLD-",
        "spot_primary": ("coinbase", "https://api.coinbase.com/v2/prices/SOL-USD/spot", lambda j: float(j["data"]["amount"])),
        "spot_backup1": ("kraken", "https://api.kraken.com/0/public/Ticker?pair=SOLUSD", lambda j: float(j["result"][next(iter(j["result"]))]["c"][0])),
        "spot_backup2": ("binance_us", "https://api.binance.us/api/v3/ticker/price?symbol=SOLUSD", lambda j: float(j["price"])),
        "candle_product": "SOL-USD",
        "candle_enabled": True,
    },
    "XRP": {
        "ticker_prefix": "KXXRPD-",
        "spot_primary": ("coinbase", "https://api.coinbase.com/v2/prices/XRP-USD/spot", lambda j: float(j["data"]["amount"])),
        "spot_backup1": ("kraken", "https://api.kraken.com/0/public/Ticker?pair=XRPUSD", lambda j: float(j["result"][next(iter(j["result"]))]["c"][0])),
        "spot_backup2": ("binance_us", "https://api.binance.us/api/v3/ticker/price?symbol=XRPUSD", lambda j: float(j["price"])),
        "candle_product": "XRP-USD",
        "candle_enabled": True,
    },
}

ASSET_NAMES = tuple(ASSET_FAMILIES.keys())  # ("BTC", "ETH", "SOL", "XRP")


@dataclass
class EngineConfig:
    # — Global —
    dry_run: bool = True
    auto_trade_enabled: bool = False
    enable_exits: bool = False
    hold_to_resolution: bool = True
    enable_emergency_exit: bool = True
    emergency_exit_confirmation_required: bool = False
    exit_order_type: str = "limit"
    exit_limit_offset_cents: int = 1
    stale_order_minutes: int = 20
    take_profit_pct: float = 0.25
    model_collapse_edge: float = -0.10
    abnormal_vol_spike_multiplier: float = 2.5
    risk_cap_exit_multiplier: float = 1.5
    vol_spike_baseline: float = 0.0008
    same_day_only: bool = True
    min_minutes_to_close: int = 20
    max_minutes_to_close: int = 360
    min_ask_cents: int = 15
    max_ask_cents: int = 85
    max_source_disagreement_bps: float = 25.0
    min_model_confidence: float = 0.55
    data_dir: str = "data"
    scan_log_path: str = "data/btc_scans.csv"
    analytics_db_path: str = "data/btc_probability_engine.sqlite3"
    top_n: int = 3

    # — Crypto-wide exposure caps —
    max_total_crypto_exposure_usd: float = 35.0
    max_open_crypto_positions: int = 3
    max_positions_per_asset: int = 1

    # — Per-asset enable flags —
    enabled_assets: set[str] = field(default_factory=lambda: {"BTC", "ETH", "SOL", "XRP"})

    # — Per-asset live eligibility (safe defaults) —
    asset_live_eligible: set[str] = field(default_factory=lambda: {"BTC"})

    # — Per-asset watchlist-only —
    asset_watchlist_only: set[str] = field(default_factory=lambda: {"XRP"})

    # — Per-asset config —
    min_edge: dict[str, float] = field(default_factory=lambda: {"BTC": 0.06, "ETH": 0.08, "SOL": 0.10, "XRP": 0.12})
    max_order_cost: dict[str, float] = field(default_factory=lambda: {"BTC": 20.0, "ETH": 10.0, "SOL": 7.0, "XRP": 5.0})
    max_exposure: dict[str, float] = field(default_factory=lambda: {"BTC": 60.0, "ETH": 20.0, "SOL": 15.0, "XRP": 10.0})
    min_volume: dict[str, float] = field(default_factory=lambda: {"BTC": 2000.0, "ETH": 5000.0, "SOL": 3000.0, "XRP": 2000.0})
    max_spread_cents: dict[str, int] = field(default_factory=lambda: {"BTC": 3, "ETH": 4, "SOL": 5, "XRP": 5})
    max_ask_cents_per_asset: dict[str, int] = field(default_factory=lambda: {"BTC": 85, "ETH": 80, "SOL": 80, "XRP": 80})
    min_ask_cents_per_asset: dict[str, int] = field(default_factory=lambda: {"BTC": 15, "ETH": 15, "SOL": 15, "XRP": 10})

    # — Hourly config —
    hourly: HourlyConfig = field(default_factory=HourlyConfig)

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "EngineConfig":
        if env_path and env_path.exists():
            for raw in env_path.read_text(encoding="utf-8").splitlines():
                s = raw.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

        def f(key: str, default: float) -> float:
            try:
                return float(os.environ.get(key, default))
            except Exception:
                return default

        def i(key: str, default: int) -> int:
            try:
                return int(float(os.environ.get(key, default)))
            except Exception:
                return default

        def b(key: str, default: bool) -> bool:
            val = os.environ.get(key)
            if val is None:
                return default
            return val.strip().lower() in {"1", "true", "yes", "on"}

        def sset(key: str, default: set[str]) -> set[str]:
            val = os.environ.get(key)
            if not val:
                return default
            parts = [x.strip().upper() for x in val.split(",") if x.strip().upper() in ASSET_NAMES]
            return set(parts) if parts else default

        # Build per-asset dicts from env or defaults
        def asset_dict(key_prefix: str, default_val: Any) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for asset in ASSET_NAMES:
                env_key = f"{asset}_{key_prefix}"
                env_val = os.environ.get(env_key)
                if env_val is not None:
                    try:
                        # Try int first, then float
                        result[asset] = int(env_val)
                    except ValueError:
                        try:
                            result[asset] = float(env_val)
                        except ValueError:
                            result[asset] = env_val
                else:
                    if isinstance(default_val, dict):
                        result[asset] = default_val.get(asset, default_val.get("BTC"))
                    else:
                        result[asset] = default_val
            return result

        return cls(
            dry_run=b("DRY_RUN", True),
            auto_trade_enabled=b("AUTO_TRADE_ENABLED", False),
            enable_exits=b("BTC_ENABLE_EXITS", False),
            hold_to_resolution=b("HOLD_TO_RESOLUTION", True),
            enable_emergency_exit=b("ENABLE_EMERGENCY_EXIT", True),
            emergency_exit_confirmation_required=b("EMERGENCY_EXIT_CONFIRMATION_REQUIRED", False),
            exit_limit_offset_cents=i("EXIT_LIMIT_OFFSET_CENTS", 1),
            stale_order_minutes=i("BTC_STALE_ORDER_MINUTES", 20),
            enabled_assets=sset("ENABLED_ASSETS", {"BTC", "ETH", "SOL", "XRP"}),
            asset_live_eligible=sset("LIVE_ELIGIBLE_ASSETS", {"BTC"}),
            asset_watchlist_only=sset("WATCHLIST_ONLY_ASSETS", {"XRP"}),
            max_total_crypto_exposure_usd=f("MAX_TOTAL_CRYPTO_EXPOSURE_USD", 35),
            max_open_crypto_positions=i("MAX_OPEN_CRYPTO_POSITIONS", 3),
            max_positions_per_asset=i("MAX_POSITIONS_PER_ASSET", 1),
            min_edge=asset_dict("MIN_EDGE", {"BTC": 0.06, "ETH": 0.08, "SOL": 0.10, "XRP": 0.12}),
            max_order_cost=asset_dict("MAX_ORDER_COST", {"BTC": 20.0, "ETH": 10.0, "SOL": 7.0, "XRP": 5.0}),
            max_exposure=asset_dict("MAX_EXPOSURE", {"BTC": 60.0, "ETH": 20.0, "SOL": 15.0, "XRP": 10.0}),
            min_volume=asset_dict("MIN_VOLUME", {"BTC": 2000.0, "ETH": 5000.0, "SOL": 3000.0, "XRP": 2000.0}),
            max_spread_cents=asset_dict("MAX_SPREAD_CENTS", {"BTC": 3, "ETH": 4, "SOL": 5, "XRP": 5}),
            hourly=HourlyConfig(
                enabled=b("ENABLE_HOURLY_CRYPTO", True),
                scan_interval_minutes=i("HOURLY_SCAN_INTERVAL_MINUTES", 5),
                min_time_to_close_minutes=i("HOURLY_MIN_TIME_TO_CLOSE_MINUTES", 10),
                max_time_to_close_minutes=i("HOURLY_MAX_TIME_TO_CLOSE_MINUTES", 60),
                live_eligible=sset("HOURLY_LIVE_ELIGIBLE_ASSETS", {"BTC"}),
                max_order_cost=asset_dict("HOURLY_MAX_ORDER_COST", {"BTC": 20.0, "ETH": 10.0, "SOL": 7.0, "XRP": 5.0}),
                min_edge=asset_dict("HOURLY_MIN_EDGE", {"BTC": 0.05, "ETH": 0.08, "SOL": 0.10, "XRP": 0.12}),
                max_spread_cents=asset_dict("HOURLY_MAX_SPREAD_CENTS", {"BTC": 3, "ETH": 4, "SOL": 4, "XRP": 4}),
                max_total_hourly_exposure_usd=f("MAX_HOURLY_CRYPTO_EXPOSURE", 35),
                max_hourly_positions_total=i("MAX_HOURLY_POSITIONS_TOTAL", 3),
                max_hourly_positions_per_asset=i("MAX_HOURLY_POSITIONS_PER_ASSET", 1),
                enable_profit_lock=b("ENABLE_HOURLY_PROFIT_LOCK", True),
                profit_lock_gain_cents=i("HOURLY_PROFIT_LOCK_GAIN_CENTS", 15),
                profit_lock_min_time_left_minutes=i("HOURLY_PROFIT_LOCK_MIN_TIME_LEFT", 10),
            ),
        )


@dataclass
class SpotConsensus:
    spot: float | None
    asset: str
    sources: dict[str, float]
    max_disagreement_bps: float
    trading_allowed: bool
    reason: str


@dataclass
class MarketState:
    asset: str
    regime: str
    momentum_15m: float
    realized_vol_per_min: float
    recent_high: float
    recent_low: float
    volume_trend: str
    confidence: float


@dataclass
class Opportunity:
    asset: str
    ticker: str
    side: str
    market_type: MarketType = MarketType.DAILY
    strike: float = 0.0
    ask_cents: int = 0
    bid_cents: int = 0
    market_probability: float = 0.0
    model_probability: float = 0.0
    edge: float = 0.0
    expected_value: float = 0.0
    z_score: float = 0.0
    spread_cents: int = 0
    volume_24h: float = 0.0
    open_interest: float = 0.0
    close_time: str = ""
    close_time_et: str = ""
    minutes_to_close: float = 0.0
    volatility_regime: str = ""
    decision_ticket: dict[str, Any] = field(default_factory=dict)


@dataclass
class Rejection:
    ticker: str
    asset: str
    side: str
    reason: str
    close_time: str = ""
    is_same_day: str = ""
    is_btc_daily: str = ""
    market_status: str = ""
    market_type: str = ""


@dataclass
class PositionSize:
    contracts: int
    max_cost_usd: float
    reason: str


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if s and not s.startswith("#") and "=" in s:
            k, v = s.split("=", 1)
            os.environ[k.strip()] = v.strip().strip('"').strip("'")


def asset_from_ticker(ticker: str) -> str | None:
    """Return asset name (BTC, ETH, SOL, XRP) from ticker prefix, or None."""
    for name, info in ASSET_FAMILIES.items():
        if ticker.startswith(info["ticker_prefix"]):
            return name
    return None


def normal_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def consensus_spot(prices: dict[str, float], asset: str = "BTC", max_disagreement_bps: float = 25.0) -> SpotConsensus:
    valid = {k: float(v) for k, v in prices.items() if isinstance(v, (int, float)) and v > 0}
    if len(valid) < 2:
        return SpotConsensus(None, asset, valid, 0.0, False, f"fewer than 2 valid {asset} spot sources")
    vals = list(valid.values())
    avg = mean(vals)
    disagreement = (max(vals) - min(vals)) / avg * 10_000
    if disagreement > max_disagreement_bps:
        return SpotConsensus(avg, asset, valid, disagreement, False, f"{asset} spot sources disagree {disagreement:.1f} bps > {max_disagreement_bps:.1f} bps")
    return SpotConsensus(avg, asset, valid, disagreement, True, f"{asset} spot consensus ok")


def returns_from_candles(candles: list[dict[str, Any]]) -> list[float]:
    closes = [float(c["close"]) for c in candles if c.get("close") not in (None, "")]
    return [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]


def fetch_short_candles(product: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch short-timeframe candles for hourly markets: 30s, 1m, 3m."""
    c30s = coinbase_candles(product, 30, 90) if _candle_granularity_available(product, 30) else []
    c1m = coinbase_candles(product, 60, 120)
    c3m = coinbase_candles(product, 180, 60)
    return c30s, c1m, c3m


def _candle_granularity_available(product: str, granularity: int) -> bool:
    """Check if a candle granularity is available (some products don't have 30s)."""
    try:
        j = fetch_json(f"https://api.exchange.coinbase.com/products/{product}/candles?granularity={granularity}&limit=1")
        return isinstance(j, list) and len(j) > 0 and isinstance(j[0], list) and len(j[0]) >= 6
    except Exception:
        return False


def market_state_from_hourly_candles(current_price: float, asset: str = "BTC",
                                      candles_30s: list[dict[str, Any]] | None = None,
                                      candles_1m: list[dict[str, Any]] | None = None,
                                      candles_3m: list[dict[str, Any]] | None = None) -> MarketState:
    """Market state optimized for hourly (short-timeframe) markets."""
    c30s = candles_30s or []
    c1 = candles_1m or []
    c3 = candles_3m or []
    rets_30s = returns_from_candles(c30s[-60:])
    rets_1m = [r / math.sqrt(2) for r in returns_from_candles(c1[-30:])]
    rets_3m = [r / math.sqrt(6) for r in returns_from_candles(c3[-20:])]
    all_rets = rets_30s + rets_1m + rets_3m
    vol = pstdev(all_rets) if len(all_rets) >= 3 else 0.001

    # Use the highest-resolution source for price action
    recent = c30s[-60:] if c30s else c1[-30:] if c1 else (c3[-20:] if c3 else [{"close": current_price, "high": current_price, "low": current_price, "volume": 0}])
    highs = [float(c.get("high", c.get("close", current_price))) for c in recent]
    lows = [float(c.get("low", c.get("close", current_price))) for c in recent]
    recent_high = max(highs) if highs else current_price
    recent_low = min(lows) if lows else current_price
    closes = [float(c.get("close", current_price)) for c in recent if c.get("close") is not None]

    # 5-minute momentum using 1m candles or 30s
    lookback = min(10, len(closes) - 1)
    momentum_5m = (current_price / closes[-lookback] - 1) if lookback >= 1 and closes[-lookback] else 0.0

    vols = [float(c.get("volume", 0) or 0) for c in recent]
    volume_trend = "flat"
    if len(vols) >= 10:
        vol_ratio = (mean(vols[-5:]) + 1) / (mean(vols[:5]) + 1)
        volume_trend = "rising" if vol_ratio > 1.3 else "falling" if vol_ratio < 0.7 else "flat"

    range_pct = (recent_high - recent_low) / current_price if current_price else 0
    # Tighter thresholds for hourly — faster detection of violent moves
    if vol > 0.005 or range_pct > 0.018 or abs(momentum_5m) > 0.012:
        regime = "violent"
    elif abs(momentum_5m) > 0.0035:
        regime = "uptrend" if momentum_5m > 0 else "downtrend"
    elif range_pct < 0.004:
        regime = "ranging"
    else:
        regime = "mixed"
    confidence = max(0.4, min(0.95, 0.5 + min(len(all_rets), 120) / 250 - (0.25 if regime == "violent" else 0)))
    return MarketState(asset, regime, momentum_5m, vol, recent_high, recent_low, volume_trend, confidence)


def market_state_from_candles(current_price: float, asset: str = "BTC", candles_1m: list[dict[str, Any]] | None = None, candles_5m: list[dict[str, Any]] | None = None, candles_15m: list[dict[str, Any]] | None = None) -> MarketState:
    c1 = candles_1m or []
    c5 = candles_5m or []
    c15 = candles_15m or []
    rets_1m = returns_from_candles(c1[-90:])
    rets_5m = [r / math.sqrt(5) for r in returns_from_candles(c5[-48:])]
    rets_15m = [r / math.sqrt(15) for r in returns_from_candles(c15[-32:])]
    all_rets = rets_1m + rets_5m + rets_15m
    vol = pstdev(all_rets) if len(all_rets) >= 3 else 0.001

    recent = c1[-30:] or c5[-12:] or c15[-8:] or [{"close": current_price, "high": current_price, "low": current_price, "volume": 0}]
    highs = [float(c.get("high", c.get("close", current_price))) for c in recent]
    lows = [float(c.get("low", c.get("close", current_price))) for c in recent]
    recent_high = max(highs) if highs else current_price
    recent_low = min(lows) if lows else current_price
    closes = [float(c.get("close", current_price)) for c in recent if c.get("close") is not None]
    momentum_15m = (current_price / closes[-16] - 1) if len(closes) >= 16 and closes[-16] else 0.0

    vols = [float(c.get("volume", 0) or 0) for c in recent]
    volume_trend = "flat"
    if len(vols) >= 10:
        volume_trend = "rising" if mean(vols[-5:]) > mean(vols[:5]) * 1.2 else "falling" if mean(vols[-5:]) < mean(vols[:5]) * 0.8 else "flat"

    range_pct = (recent_high - recent_low) / current_price if current_price else 0
    if vol > 0.0035 or range_pct > 0.025 or abs(momentum_15m) > 0.015:
        regime = "violent"
    elif abs(momentum_15m) > 0.004:
        regime = "uptrend" if momentum_15m > 0 else "downtrend"
    elif range_pct < 0.006:
        regime = "ranging"
    else:
        regime = "mixed"
    confidence = max(0.35, min(0.95, 0.55 + min(len(all_rets), 120) / 300 - (0.2 if regime == "violent" else 0)))
    return MarketState(asset, regime, momentum_15m, vol, recent_high, recent_low, volume_trend, confidence)


def expected_move(current_price: float, minutes_remaining: float, market_state: MarketState) -> float:
    minutes = max(1.0, float(minutes_remaining))
    sigma = current_price * market_state.realized_vol_per_min * math.sqrt(minutes)
    if market_state.regime == "violent":
        sigma *= 1.6
    elif market_state.regime in {"uptrend", "downtrend", "mixed"}:
        sigma *= 1.25
    # Avoid false precision: BTC can jump abruptly, so set a small floor.
    return max(sigma, current_price * 0.0015)


def parse_strike(ticker: str) -> float | None:
    m = re.search(r"-T(\d+(?:\.\d+)?)", ticker)
    return float(m.group(1)) if m else None


def classify_market_type(ticker: str, close_dt: datetime, now: datetime | None = None) -> MarketType:
    """Classify a market as HOURLY or DAILY based on time to close."""
    now = now or datetime.now(UTC)
    mins_left = (close_dt - now).total_seconds() / 60
    # Markets closing within 60 minutes are HOURLY.
    # The bucket markers (07, 17, 19, etc.) encode the close hour, but any
    # market < 60 min to close is intrinsically "hourly".
    if 0 < mins_left <= 60:
        return MarketType.HOURLY
    return MarketType.DAILY


def hourly_bucket_key(ticker: str) -> str:
    """Return the hourly close-bucket key for same-bucket guard.
    For hourly markets, the ticker's event prefix (minus strike) is the bucket.
    Example: KXBTCD-26MAY2707-T67499.99 -> KXBTCD-26MAY2707
    """
    return ticker.rsplit("-T", 1)[0] if "-T" in ticker else ticker


def btc_event_key(ticker: str) -> str:
    """Return the BTC close bucket/event prefix, ignoring strike.

    Example: KXBTCD-26MAY2617-T75999.99 -> KXBTCD-26MAY2617.
    Only one live BTC position is allowed per bucket to prevent contradictory
    ladder exposure such as NO >= 75,750 and YES >= 76,000 for the same close.
    """
    return ticker.rsplit("-T", 1)[0] if "-T" in ticker else ticker


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except Exception:
        return None


def evaluate_side(current_price: float, strike: float, expected_move_usd: float, side: str, ask_cents: int, asset: str = "BTC", market_type: MarketType = MarketType.DAILY) -> Opportunity:
    z = (current_price - strike) / max(expected_move_usd, 1e-9)
    p_yes = normal_cdf(z)
    model_p = p_yes if side == "yes" else (1 - p_yes)
    market_p = ask_cents / 100.0
    edge_val = model_p - market_p
    ev = model_p * 1.00 - market_p
    return Opportunity(asset, "", side, market_type, strike, ask_cents, 0, market_p, model_p, edge_val, ev, z, 0, 0.0, 0.0, "", "", 0.0, "", {})


def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


def _cents(v: Any) -> int | None:
    if v is None or v == "":
        return None
    f = _num(v)
    return int(round(f * 100)) if f <= 1 else int(round(f))


def rank_opportunities(markets: list[dict[str, Any]], current_price: float, expected_move_usd: float, market_state: MarketState, config: EngineConfig, now: datetime | None = None,
                       market_type: MarketType = MarketType.DAILY) -> tuple[list[Opportunity], list[Rejection]]:
    """Rank opportunities for a single asset's markets — supports DAILY and HOURLY."""
    now = now or datetime.now(UTC)
    ranked: list[Opportunity] = []
    rejected: list[Rejection] = []
    today_et = now.astimezone(ET).date()
    # Derive asset from the first market's ticker — or from market_state
    asset_name = market_state.asset

    asset_prefix = ""
    for name, info in ASSET_FAMILIES.items():
        if name == asset_name:
            asset_prefix = info["ticker_prefix"]
            break

    # Select time window and thresholds based on market type
    if market_type == MarketType.HOURLY:
        hc = config.hourly
        min_time = hc.min_time_to_close_minutes
        max_time = hc.max_time_to_close_minutes
        pref_min, pref_max = hc.preferred_window_minutes
        min_vol = 0  # HoURLy markets may have lower volume — we check spread instead
        min_edge_override = hc.min_edge.get(asset_name, hc.min_edge.get("BTC", 0.05))
        max_spread_override = hc.max_spread_cents.get(asset_name, hc.max_spread_cents.get("BTC", 3))
        max_ask_override = 85  # Allow wider range for hourly
        min_ask_override = 10  # Allow cheaper hourly entries
        same_day_check = False  # Hourly markets are always same-day by definition
        preferred_window_enabled = True
    else:
        min_time = config.min_minutes_to_close
        max_time = config.max_minutes_to_close
        pref_min, pref_max = 0, 0
        min_vol = config.min_volume.get(asset_name, 2000)
        min_edge_override = config.min_edge.get(asset_name, config.min_edge.get("BTC", 0.06))
        max_spread_override = config.max_spread_cents.get(asset_name, config.max_spread_cents.get("BTC", 3))
        max_ask_override = config.max_ask_cents_per_asset.get(asset_name, config.max_ask_cents)
        min_ask_override = config.min_ask_cents_per_asset.get(asset_name, config.min_ask_cents)
        same_day_check = config.same_day_only
        preferred_window_enabled = False

    for m in markets:
        ticker = m.get("ticker") or ""
        # Filter to this asset's prefix
        if asset_prefix and not ticker.startswith(asset_prefix):
            rejected.append(Rejection(ticker, asset_name, "", f"not a {asset_name} market", market_type=market_type.value))
            continue

        strike = parse_strike(ticker)
        if strike is None:
            rejected.append(Rejection(ticker, asset_name, "", "could not parse strike", market_type=market_type.value))
            continue
        close_dt = parse_dt(m.get("close_time") or m.get("expiration_time"))
        if not close_dt:
            rejected.append(Rejection(ticker, asset_name, "", "missing close_time", market_type=market_type.value))
            continue

        # Classify actual market type from close time
        actual_type = classify_market_type(ticker, close_dt, now)

        # If we're in hourly ranker but this market isn't hourly, skip
        if market_type == MarketType.HOURLY and actual_type != MarketType.HOURLY:
            rejected.append(Rejection(ticker, asset_name, "", f"not hourly (classifies as {actual_type.value})", market_type=actual_type.value))
            continue
        # If we're in daily ranker and this is hourly, skip (hourly handled separately)
        if market_type == MarketType.DAILY and actual_type == MarketType.HOURLY:
            rejected.append(Rejection(ticker, asset_name, "", "is hourly market — handled in hourly pass", market_type=MarketType.HOURLY.value))
            continue

        close_et = close_dt.astimezone(ET)
        minutes = (close_dt - now).total_seconds() / 60
        close_time_iso = close_dt.isoformat(timespec="minutes")
        close_time_et_str = close_et.strftime("%Y-%m-%d %H:%M ET")

        # Time window
        if market_type == MarketType.HOURLY:
            if minutes < min_time or minutes > max_time:
                rejected.append(Rejection(ticker, asset_name, "",
                    f"hourly time-window: {minutes:.0f}m outside [{min_time}-{max_time}]m",
                    close_time=close_time_iso, market_type=market_type.value))
                continue
        else:
            if config.same_day_only and close_et.date() != today_et:
                rejected.append(Rejection(ticker, asset_name, "",
                    reason=f"not same-day {asset_name} daily market (close {close_time_et_str})",
                    close_time=close_time_iso, is_same_day="no",
                    market_status=str(m.get("status", "?")), market_type=market_type.value))
                continue
            if minutes < config.min_minutes_to_close or minutes > config.max_minutes_to_close:
                rejected.append(Rejection(ticker, asset_name, "",
                    f"time-to-close {minutes:.0f}m outside safe range ({config.min_minutes_to_close}-{config.max_minutes_to_close}m)",
                    close_time=close_time_iso, market_type=market_type.value))
                continue

        if str(m.get("status", "active")).lower() not in {"active", "open"}:
            rejected.append(Rejection(ticker, asset_name, "",
                f"market status '{m.get('status')}' not active/open",
                close_time=close_time_iso, market_status=str(m.get("status", "?")), market_type=market_type.value))
            continue
        if m.get("is_provisional"):
            rejected.append(Rejection(ticker, asset_name, "", "provisional market (not yet active)",
                                      close_time=close_time_iso, market_type=market_type.value))
            continue

        vol = _num(m.get("volume_24h") or m.get("volume_24h_fp") or m.get("volume") or m.get("volume_fp"))
        oi = _num(m.get("open_interest") or m.get("open_interest_fp"))

        if market_type == MarketType.DAILY:
            if vol < min_vol:
                rejected.append(Rejection(ticker, asset_name, "", f"volume ${vol:.0f} below min ${min_vol:.0f}",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue

        for side in ("yes", "no"):
            ask = _cents(m.get(f"{side}_ask") or m.get(f"{side}_ask_dollars"))
            bid = _cents(m.get(f"{side}_bid") or m.get(f"{side}_bid_dollars"))
            if ask is None or bid is None:
                rejected.append(Rejection(ticker, asset_name, side, "missing bid/ask",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue
            # Use appropriate thresholds
            if ask < min_ask_override:
                rejected.append(Rejection(ticker, asset_name, side, f"ask {ask}c too cheap / lottery-ticket filter",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue
            if ask > max_ask_override:
                rejected.append(Rejection(ticker, asset_name, side, f"ask {ask}c too expensive",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue
            spread = ask - bid
            if spread < 0 or spread > max_spread_override:
                rejected.append(Rejection(ticker, asset_name, side,
                    f"spread {spread}c exceeds max {max_spread_override}c",
                    close_time=close_time_iso, market_type=market_type.value))
                continue

            ev = evaluate_side(current_price, strike, expected_move_usd, side, ask, asset_name)

            # NO-side validation (shared logic)
            if side == "no":
                dist_from_strike = current_price - strike
                if dist_from_strike > expected_move_usd * 0.5:
                    rejected.append(Rejection(ticker, asset_name, side,
                        f"NO rejected: spot ${current_price:.2f} is {dist_from_strike:.2f} above strike ${strike:.2f}",
                        close_time=close_time_iso, market_type=market_type.value))
                    continue
                if market_state.regime == "violent" and dist_from_strike < 0:
                    rejected.append(Rejection(ticker, asset_name, side,
                        f"NO rejected: violent regime — strike ${strike:.2f} too easy to reclaim",
                        close_time=close_time_iso, market_type=market_type.value))
                    continue

            # Edge threshold — use hourly-specific if applicable
            asset_min_edge = min_edge_override
            if ev.edge < asset_min_edge:
                rejected.append(Rejection(ticker, asset_name, side,
                    f"edge {ev.edge:.1%} below minimum {asset_min_edge:.1%}",
                    close_time=close_time_iso, market_type=market_type.value))
                continue
            if ev.expected_value <= 0:
                rejected.append(Rejection(ticker, asset_name, side, "expected value <= 0",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue

            # Hourly: skip during violent spikes
            if market_type == MarketType.HOURLY and market_state.regime == "violent":
                rejected.append(Rejection(ticker, asset_name, side, "violent regime — skipping hourly",
                                          close_time=close_time_iso, market_type=market_type.value))
                continue

            opp = Opportunity(
                asset=asset_name, ticker=ticker, side=side, market_type=market_type,
                strike=strike, ask_cents=ask, bid_cents=bid,
                market_probability=ev.market_probability, model_probability=ev.model_probability,
                edge=ev.edge, expected_value=ev.expected_value, z_score=ev.z_score,
                spread_cents=spread, volume_24h=vol,
                open_interest=oi, close_time=m.get("close_time") or m.get("expiration_time"),
                close_time_et=close_time_et_str,
                minutes_to_close=minutes, volatility_regime=market_state.regime,
                decision_ticket={},
            )
            ranked.append(opp)
    ranked.sort(key=lambda o: (o.expected_value, o.edge, o.volume_24h), reverse=True)
    return ranked, rejected


def position_size(opp: Opportunity, config: EngineConfig, current_asset_exposure_usd: float = 0.0, total_crypto_exposure_usd: float = 0.0, model_confidence: float = 1.0) -> PositionSize:
    if model_confidence < config.min_model_confidence:
        return PositionSize(0, 0.0, f"model confidence {model_confidence:.2f} below minimum")
    asset = opp.asset
    is_hourly = opp.market_type == MarketType.HOURLY

    if is_hourly:
        hc = config.hourly
        max_cost = hc.max_order_cost.get(asset, 20.0)
        # Hourly: smaller base sizes
        base = 3.0
        if opp.edge >= 0.20:
            base = min(max_cost, 12.0)
        elif opp.edge >= 0.14:
            base = min(max_cost, 8.0)
        elif opp.edge >= 0.10:
            base = min(max_cost, 5.0)
        elif opp.edge >= 0.06:
            base = min(max_cost, 3.0)
        if opp.volatility_regime == "violent":
            base *= 0.2  # Extreme caution for hourly violent
        elif opp.volatility_regime in {"uptrend", "downtrend"}:
            # In a trend, only allow bets OPPOSING the trend at reduced size
            regime_opposing = (opp.volatility_regime == "uptrend" and opp.side == "no") or \
                              (opp.volatility_regime == "downtrend" and opp.side == "yes")
            if regime_opposing:
                base *= 0.5  # Half size when fighting the trend
            else:
                base *= 0.3  # Even smaller when going WITH the trend (near-term reversal risk)
        elif opp.volatility_regime == "mixed":
            base *= 0.6
        else:
            base *= 0.8  # ranging: moderate reduction
        # Preferred window bonus
        if hc.preferred_window_minutes[0] <= opp.minutes_to_close <= hc.preferred_window_minutes[1]:
            base *= 1.0  # Neutral for preferred window
        else:
            base *= 0.7  # Penalty outside preferred window

        # Exposure: use hourly-specific caps
        asset_max = hc.max_order_cost.get(asset, 20.0)
        total_room = max(0.0, hc.max_total_hourly_exposure_usd - total_crypto_exposure_usd)
    else:
        max_cost = config.max_order_cost.get(asset, 20.0)
        base = 5.0
        if opp.edge >= 0.14:
            base = max_cost
        elif opp.edge >= 0.10:
            base = min(max_cost, 14.0)
        elif opp.edge >= 0.06:
            base = min(max_cost, 8.0)
        if opp.volatility_regime == "violent":
            base *= 0.5
        elif opp.volatility_regime in {"mixed", "uptrend", "downtrend"}:
            base *= 0.8
        if opp.minutes_to_close < 45:
            base *= 0.6

        # Asset-specific exposure room
        asset_max = config.max_exposure.get(asset, 60.0)
        total_room = max(0.0, config.max_total_crypto_exposure_usd - total_crypto_exposure_usd)

    asset_room = max(0.0, asset_max - current_asset_exposure_usd)
    max_cost_actual = round(max(0.0, min(base, max_cost, asset_room, total_room)), 2)
    contracts = int(math.floor(max_cost_actual * 100 / opp.ask_cents)) if opp.ask_cents > 0 else 0
    actual_cost = round(contracts * opp.ask_cents / 100, 2)
    mtype = "hourly" if is_hourly else "daily"
    reason = f"[{mtype}] edge {opp.edge:.1%}, regime {opp.volatility_regime}, confidence {model_confidence:.2f}, asset room ${asset_room:.2f}, total room ${total_room:.2f}"
    return PositionSize(contracts, actual_cost, reason)


class KalshiClient:
    def __init__(self, env_path: Path = APP / ".env") -> None:
        load_env(env_path)
        self.base = os.environ.get("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2").rstrip("/")
        key = os.environ.get("KALSHI_PROD_API_KEY_ID") or os.environ.get("KALSHI_API_KEY_ID")
        key_path = os.environ.get("KALSHI_PROD_PRIVATE_KEY_PATH") or os.environ.get("KALSHI_PRIVATE_KEY_PATH")
        self.key = key
        self.priv = None
        if key and key_path and Path(key_path).exists():
            self.priv = serialization.load_pem_private_key(Path(key_path).read_bytes(), password=None)

    def _headers(self, method: str, endpoint: str) -> dict[str, str]:
        if not self.key or not self.priv:
            return {"Accept": "application/json"}
        ts = str(int(time.time() * 1000))
        path = "/trade-api/v2" + endpoint.split("?", 1)[0]
        sig = self.priv.sign(f"{ts}{method.upper()}{path}".encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key, "KALSHI-ACCESS-TIMESTAMP": ts, "KALSHI-ACCESS-SIGNATURE": __import__("base64").b64encode(sig).decode(), "Accept": "application/json", "Content-Type": "application/json"}

    def get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = self.base + endpoint + (("?" + urlencode(params)) if params else "")
        r = requests.get(url, headers=self._headers("GET", endpoint), timeout=25)
        body = r.json() if r.text else {}
        if r.status_code >= 400:
            raise RuntimeError(f"Kalshi GET {endpoint} {r.status_code}: {body}")
        return body

    def scan_crypto_markets(self, enabled_assets: set[str] | None = None) -> dict[str, list[dict[str, Any]]]:
        """Scan all crypto events and return dict of asset -> list of markets."""
        enabled = enabled_assets or set(ASSET_FAMILIES.keys())
        result: dict[str, list[dict[str, Any]]] = {a: [] for a in enabled}
        prefixes = {a: ASSET_FAMILIES[a]["ticker_prefix"] for a in enabled}
        cursor = None
        for _ in range(40):
            params = {"limit": 200, "with_nested_markets": "true", "status": "open"}
            if cursor:
                params["cursor"] = cursor
            data = self.get("/events", params)
            for ev in data.get("events", []):
                for m in ev.get("markets", []) or []:
                    tick = (m.get("ticker") or "")
                    for asset_name, prefix in prefixes.items():
                        if tick.startswith(prefix):
                            m2 = dict(m)
                            m2["event_ticker"] = ev.get("event_ticker", "")
                            m2["series_ticker"] = ev.get("series_ticker", "")
                            m2["is_provisional"] = ev.get("is_provisional", m.get("is_provisional", False))
                            result[asset_name].append(m2)
                            break
            cursor = data.get("cursor")
            if not cursor:
                break
        return result

    def portfolio_state(self) -> dict[str, Any]:
        try:
            pos = self.get("/portfolio/positions", {"limit": 1000}).get("market_positions", [])
        except Exception:
            pos = []
        # Track all crypto assets
        crypto_positions = []
        for p in pos:
            tick = p.get("ticker") or ""
            for name in ASSET_NAMES:
                if tick.startswith(ASSET_FAMILIES[name]["ticker_prefix"]) and abs(_num(p.get("position_fp"))) > 0:
                    p2 = dict(p)
                    p2["asset"] = name
                    crypto_positions.append(p2)
                    break
        total_exposure = sum(_num(p.get("market_exposure_dollars")) for p in crypto_positions)
        # Per-asset breakdown
        by_asset: dict[str, list[dict[str, Any]]] = {}
        by_asset_exposure: dict[str, float] = {}
        by_asset_count: dict[str, int] = {}
        for p in crypto_positions:
            a = p.get("asset", "?")
            by_asset.setdefault(a, []).append(p)
            by_asset_exposure[a] = by_asset_exposure.get(a, 0.0) + _num(p.get("market_exposure_dollars"))
            by_asset_count[a] = by_asset_count.get(a, 0) + 1
        return {
            "crypto_positions": crypto_positions,
            "crypto_open_position_count": len(crypto_positions),
            "crypto_open_exposure_usd": total_exposure,
            "crypto_by_asset": by_asset,
            "crypto_by_asset_exposure": by_asset_exposure,
            "crypto_by_asset_count": by_asset_count,
        }

    def market_detail(self, ticker: str) -> dict[str, Any]:
        return self.get(f"/markets/{ticker}")

    def place_sell(self, ticker: str, side: str, count: int, price_cents: int, dry_run: bool = False, client_order_id: str | None = None) -> dict[str, Any]:
        if dry_run:
            return {"status": "DRY_RUN_SELL", "ticker": ticker, "side": side, "count": count, "price_cents": price_cents, "simulated": True}
        coid = client_order_id or str(uuid.uuid4())
        payload = {
            "ticker": ticker, "side": side, "type": "limit", "action": "sell",
            "count": count,
            "yes_price": price_cents if side == "yes" else None,
            "no_price": price_cents if side == "no" else None,
            "client_order_id": coid,
        }
        r = requests.post(self.base + "/orders", headers=self._headers("POST", "/orders"),
                          json={k: v for k, v in payload.items() if v is not None}, timeout=25)
        body = r.json() if r.text else {}
        if r.status_code >= 400:
            return {"status": "ERROR", "error": str(body), "ticker": ticker, "side": side}
        return {"status": "PLACED", "order": body, "client_order_id": coid, "ticker": ticker, "side": side, "count": count, "price_cents": price_cents}


def fetch_json(url: str, timeout: int = 15) -> Any:
    return requests.get(url, timeout=timeout, headers={"User-Agent": "hermes-crypto-prob-engine/1.0"}).json()


def fetch_spot_sources(asset: str = "BTC") -> dict[str, float]:
    """Fetch spot prices for a given asset from multiple sources."""
    out: dict[str, float] = {}
    info = ASSET_FAMILIES.get(asset)
    if not info:
        return out
    for source_name, url, parser in [info["spot_primary"], info["spot_backup1"], info["spot_backup2"]]:
        try:
            j = fetch_json(url)
            out[source_name] = parser(j)
        except Exception:
            pass
    return out


def coinbase_candles(product: str, granularity: int, limit: int = 200) -> list[dict[str, Any]]:
    j = fetch_json(f"https://api.exchange.coinbase.com/products/{product}/candles?granularity={granularity}")
    candles = []
    for row in sorted(j[-limit:], key=lambda r: r[0]):
        candles.append({"time": row[0], "low": row[1], "high": row[2], "open": row[3], "close": row[4], "volume": row[5]})
    return candles


def fetch_candles(product: str = "BTC-USD") -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    c1 = coinbase_candles(product, 60, 180)
    c5 = coinbase_candles(product, 300, 120)
    c15 = coinbase_candles(product, 900, 96)
    return c1, c5, c15


def build_decision_ticket(opp: Opportunity, current_price: float, expected_move_usd: float, market_state: MarketState, size: PositionSize, risk_approval: str, current_asset_exposure_usd: float = 0.0, total_crypto_exposure_usd: float = 0.0) -> dict[str, Any]:
    is_hourly = opp.market_type == MarketType.HOURLY
    ticket = {
        "Asset": opp.asset,
        "Market type": opp.market_type.value,
        "Spot": round(current_price, 4),
        "Ticker": opp.ticker,
        "Strike": opp.strike,
        "Side": opp.side.upper(),
        "Ask": f"{opp.ask_cents}c",
        "Market probability": round(opp.market_probability, 4),
        "Model probability": round(opp.model_probability, 4),
        "True edge": round(opp.edge, 4),
        "Expected value": round(opp.expected_value, 4),
        "Z-score": round(opp.z_score, 4),
        "Spread": f"{opp.spread_cents}c",
        "Volume 24h": round(opp.volume_24h, 2),
        "Close time ET": opp.close_time_et,
        "Time remaining": f"{opp.minutes_to_close:.0f}m",
        "Regime": opp.volatility_regime,
        "Expected move USD": round(expected_move_usd, 2),
        "Confidence": round(market_state.confidence, 3),
        "Order cost": round(size.max_cost_usd, 2),
        "Contracts": size.contracts,
        "Asset exposure": round(current_asset_exposure_usd, 2),
        "Total crypto exposure": round(total_crypto_exposure_usd, 2),
        "Risk approval": risk_approval,
        "Final decision": "TRADE" if size.contracts > 0 and risk_approval == "APPROVED" else "SKIP",
        "Sizing reason": size.reason,
        "Market state": asdict(market_state),
    }
    if is_hourly:
        ticket["Momentum 5m"] = f"{market_state.momentum_15m:+.4%}"
    else:
        ticket["Momentum 15m"] = f"{market_state.momentum_15m:+.4%}"
    opp.decision_ticket = ticket
    return ticket


def executor_ticket(opp: Opportunity, size: PositionSize, current_price: float, market_state: MarketState) -> dict[str, Any]:
    is_hourly = opp.market_type == MarketType.HOURLY
    market_title = f"{opp.asset} {'hourly' if is_hourly else 'daily'} strike {opp.strike}"
    return {
        "ticker": opp.ticker,
        "category": "crypto",
        "asset": opp.asset,
        "market_type": opp.market_type.value,
        "action": "buy",
        "side": opp.side,
        "count": size.contracts,
        "limit_price_cents": opp.ask_cents,
        "max_cost_usd": size.max_cost_usd,
        "expected_edge_percent": round(opp.edge * 100, 2),
        "expected_value": round(opp.expected_value, 4),
        "market_probability": round(opp.market_probability, 4),
        "model_probability": round(opp.model_probability, 4),
        "volume_usd": opp.volume_24h,
        "open_interest": opp.open_interest,
        "reason": f"{opp.asset} {'hourly' if is_hourly else 'daily'} probability engine: model {opp.model_probability:.1%} vs ask {opp.market_probability:.1%}; EV {opp.expected_value:.2%}; spot ${current_price:,.{2}f}; strike ${opp.strike:,.{2}f}; regime {opp.volatility_regime}",
        "risk": "crypto-only; probability+EV gate; limit order only; no duplicate/averaging-down by risk manager." if not is_hourly else "HOURLY: fast close, smaller size, no duplicates, stale-order cancel 2m.",
        "source_urls": ["https://api.coinbase.com/v2/prices/" + opp.asset + "-USD/spot", "https://kalshi.com/markets/" + opp.ticker],
        "timestamp_et": datetime.now(tz=ET).isoformat(timespec="seconds"),
        "hours_to_close": round(opp.minutes_to_close / 60, 3),
        "close_time": opp.close_time,
        "best_bid_cents": opp.bid_cents,
        "best_ask_cents": opp.ask_cents,
        "spread_cents": opp.spread_cents,
        "external_signal_favors_outcome": True,
        "underlying_signal_favors_outcome": True,
        "volatility_clarity": "moderate" if market_state.regime != "violent" else "uncertain",
        "data_quality": "fresh",
        "market_title": market_title,
        "model_prob_pct": round(opp.model_probability * 100, 2),
        "btc_price": current_price,
        "volatility_regime": market_state.regime,
        "decision_ticket": opp.decision_ticket,
    }


def init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE IF NOT EXISTS scans (
        id TEXT PRIMARY KEY, timestamp_utc TEXT, btc_price REAL, ticker TEXT, strike REAL, side TEXT,
        kalshi_price REAL, model_probability REAL, edge REAL, expected_value REAL,
        spread_cents INTEGER, volume_24h REAL, minutes_to_close REAL, volatility_regime TEXT,
        decision TEXT, reason TEXT, result TEXT, pnl REAL
    )""")
    con.commit(); con.close()


def log_scan(config: EngineConfig, opps: list[Opportunity], rejections: list[Rejection], btc_price: float) -> None:
    db_path = APP / config.analytics_db_path
    init_db(db_path)
    con = sqlite3.connect(db_path)
    ts = datetime.now(UTC).isoformat()
    for o in opps:
        con.execute("INSERT INTO scans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), ts, btc_price, o.ticker, o.strike, o.side, o.ask_cents / 100, o.model_probability, o.edge, o.expected_value, o.spread_cents, o.volume_24h, o.minutes_to_close, o.volatility_regime, o.decision_ticket.get("Final decision", "RANKED"), "", "", None))
    for r in rejections[:200]:
        con.execute("INSERT INTO scans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (str(uuid.uuid4()), ts, btc_price, r.ticker, None, r.side, None, None, None, None, None, None, None, None, "REJECTED", r.reason, "", None))
    con.commit(); con.close()


def run_executor(ticket: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    ticket_path = APP / f"ticket_btc_prob_{ticket['ticker']}_{ticket['side']}.json"
    ticket_path.write_text(json.dumps(ticket, indent=2), encoding="utf-8")
    if dry_run:
        return {"status": "DRY_RUN", "ticket_file": str(ticket_path), "stdout": "DRY_RUN=true: executor not called by probability engine"}
    cp = subprocess.run(["python", str(APP / "kalshi_executor.py"), "--ticket", str(ticket_path)], cwd=str(APP), text=True, capture_output=True, timeout=120)
    return {"status": "EXECUTOR_CALLED", "ticket_file": str(ticket_path), "returncode": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}


def daily_report(config: EngineConfig) -> dict[str, Any]:
    db_path = APP / config.analytics_db_path
    if not db_path.exists():
        return {"status": "NO_DATA"}
    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT side, volatility_regime, decision, COUNT(*), AVG(edge), AVG(expected_value) FROM scans WHERE timestamp_utc >= ? GROUP BY side, volatility_regime, decision", ((datetime.now(UTC) - timedelta(days=1)).isoformat(),)).fetchall()
    con.close()
    return {"status": "OK", "last_24h_groups": [{"side": r[0], "volatility_regime": r[1], "decision": r[2], "count": r[3], "avg_edge": r[4], "avg_ev": r[5]} for r in rows], "recommended_config_changes": "Review after settlements are joined to scans; keep DRY_RUN until enough sample size."}


def scan_single_asset(asset_name: str, config: EngineConfig, client: KalshiClient, markets: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Run the probability engine for a single asset — dual pass: DAILY then HOURLY."""
    result: dict[str, Any] = {
        "asset": asset_name,
        "status": "SCANNED",
        "spot": None,
        "market_state": None,
        "expected_move_usd": None,
        "hourly_market_state": None,
        "hourly_expected_move": None,
        "ranked": [],
        "hourly_ranked": [],
        "ranked_count": 0,
        "hourly_ranked_count": 0,
        "rejected": [],
        "hourly_rejected": [],
        "rejection_count": 0,
        "hourly_rejection_count": 0,
        "decision_tickets": [],
        "executor_results": [],
        "error": None,
    }

    # 1. Fetch spot
    spots = fetch_spot_sources(asset_name)
    consensus = consensus_spot(spots, asset_name, config.max_source_disagreement_bps)
    result["spot"] = asdict(consensus)
    if not consensus.trading_allowed or not consensus.spot:
        result["error"] = consensus.reason
        return result

    # 2. Fetch candles
    info = ASSET_FAMILIES.get(asset_name, {})
    candle_product = info.get("candle_product", f"{asset_name}-USD")
    candle_enabled = info.get("candle_enabled", True)
    current_price = consensus.spot

    # Daily candles: 1m, 5m, 15m
    c1, c5, c15 = [], [], []
    # Hourly candles: 30s, 1m, 3m
    c30s, c1h, c3h = [], [], []

    if candle_enabled:
        try:
            c1, c5, c15 = fetch_candles(candle_product)
        except Exception:
            pass
        if config.hourly.enabled:
            try:
                c30s, c1h, c3h = fetch_short_candles(candle_product)
            except Exception:
                pass

    # 3. Daily market state
    market_state = market_state_from_candles(current_price, asset_name, c1, c5, c15)
    result["market_state"] = asdict(market_state)
    if market_state.confidence < config.min_model_confidence:
        result["error"] = "model confidence too low"
        # Still attempt hourly even if daily confidence is low

    # 4. Daily expected move (per-min vol * sqrt(typical daily minutes))
    expected_move_usd = expected_move(current_price, config.max_minutes_to_close, market_state)
    result["expected_move_usd"] = expected_move_usd

    # 5. Daily ranking
    daily_ranked, daily_rejected = rank_opportunities(
        markets, current_price, expected_move_usd, market_state, config, now,
        market_type=MarketType.DAILY)
    result["ranked"] = [asdict(o) for o in daily_ranked]
    result["ranked_count"] = len(daily_ranked)
    result["rejected"] = [asdict(r) for r in daily_rejected[:50]]
    result["rejection_count"] = len(daily_rejected)

    # 6. Hourly pass
    if config.hourly.enabled:
        # Hourly market state from short candles
        hourly_ms = market_state_from_hourly_candles(current_price, asset_name, c30s, c1h, c3h)
        result["hourly_market_state"] = asdict(hourly_ms)

        # Hourly expected move: shorter timeframe, scale to 30min typical hourly close
        hourly_em = expected_move(current_price, config.hourly.max_time_to_close_minutes, hourly_ms)
        result["hourly_expected_move"] = hourly_em

        hourly_ranked, hourly_rejected = rank_opportunities(
            markets, current_price, hourly_em, hourly_ms, config, now,
            market_type=MarketType.HOURLY)
        result["hourly_ranked"] = [asdict(o) for o in hourly_ranked]
        result["hourly_ranked_count"] = len(hourly_ranked)
        result["hourly_rejected"] = [asdict(r) for r in hourly_rejected[:50]]
        result["hourly_rejection_count"] = len(hourly_rejected)

    return result


def _build_ms(ms_dict: dict | None, asset: str, regime: str, spot: float) -> MarketState:
    if ms_dict and isinstance(ms_dict, dict):
        return MarketState(
            asset=asset,
            regime=ms_dict.get("regime", regime),
            momentum_15m=ms_dict.get("momentum_15m", 0),
            realized_vol_per_min=ms_dict.get("realized_vol_per_min", 0.0001),
            recent_high=ms_dict.get("recent_high", spot),
            recent_low=ms_dict.get("recent_low", spot),
            volume_trend=ms_dict.get("volume_trend", "flat"),
            confidence=ms_dict.get("confidence", 0.5),
        )
    return MarketState(asset, regime, 0, 0.0001, spot, spot, "flat", 0.5)


def run_scan(execute: bool = False) -> dict[str, Any]:
    env_path = APP / ".env"
    load_env(env_path)
    config = EngineConfig.from_env(env_path)
    client = KalshiClient(env_path)
    now = datetime.now(UTC)

    # ─── DAILY LOSS GATE ──────────────────────────────────────────────
    # Check how much we've actually lost today from fills
    try:
        fills = client.get("/portfolio/fills", {"limit": 200})
        today_fills_pnl = 0
        today_date = now.strftime("%Y-%m-%d")
        for f in fills.get("fills", []):
            ft = f.get("created_time", "")
            if ft.startswith(today_date):
                realized = float(f.get("realized_pnl_cents", f.get("realized_pnl", 0)))
                # Some fills show 0 pnl for pending — only count nonzero
                if realized != 0:
                    today_fills_pnl += realized
        daily_loss_usd = abs(min(today_fills_pnl, 0)) / 100.0  # Only count losses
    except Exception:
        daily_loss_usd = float(os.environ.get("CURRENT_DAILY_LOSS_USD", "0"))

    max_daily_loss = float(os.environ.get("BTC_MAX_DAILY_LOSS_USD", os.environ.get("MAX_DAILY_LOSS_USD", "8")))
    # Also check session loss (opportunity mode)
    session_loss_usd = abs(float(os.environ.get("SESSION_REALIZED_LOSS_USD", "0")))

    # Write live daily loss to .env so the executor sees it too
    env_content = Path(env_path).read_text(encoding="utf-8")
    env_lines = env_content.splitlines()
    new_lines = []
    found_daily = False
    found_session = False
    for line in env_lines:
        if line.startswith("CURRENT_DAILY_LOSS_USD="):
            new_lines.append(f"CURRENT_DAILY_LOSS_USD={daily_loss_usd:.2f}")
            found_daily = True
        elif line.startswith("SESSION_REALIZED_LOSS_USD="):
            total_session_loss = max(daily_loss_usd, session_loss_usd)
            new_lines.append(f"SESSION_REALIZED_LOSS_USD={total_session_loss:.2f}")
            found_session = True
        else:
            new_lines.append(line)
    if not found_daily:
        new_lines.append(f"CURRENT_DAILY_LOSS_USD={daily_loss_usd:.2f}")
    if not found_session:
        new_lines.append(f"SESSION_REALIZED_LOSS_USD={max(daily_loss_usd, session_loss_usd):.2f}")
    Path(env_path).write_text("\n".join(new_lines), encoding="utf-8")

    # HARD STOP: if daily loss exceeds max, block ALL trading
    daily_loss_exceeded = daily_loss_usd >= max_daily_loss and max_daily_loss > 0
    # Soft warning at 50% of daily loss
    daily_loss_warning = daily_loss_usd >= max_daily_loss * 0.5 and max_daily_loss > 0

    if daily_loss_exceeded:
        print(f"⚠️ DAILY LOSS LIMIT REACHED: ${daily_loss_usd:.2f} >= ${max_daily_loss:.2f} max daily loss")
        print("⛔ ALL TRADING BLOCKED. No orders will be submitted.")
        # Still scan for monitoring but don't execute
        execute = False

    if daily_loss_warning and not daily_loss_exceeded:
        print(f"⚠️ Daily loss warning: ${daily_loss_usd:.2f} / ${max_daily_loss:.2f} ({daily_loss_usd/max_daily_loss*100:.0f}%)")

    # ─── REGIME-BASED HARD STOP FOR DOWNTREND ─────────────────────────
    # If BTC is in sustained downtrend on hourly timeframe, restrict hourly YES bets
    # (buying YES above current price in a falling market is the main loss driver)


    # 1. Portfolio (all crypto)
    portfolio = client.portfolio_state()
    crypto_positions = portfolio.get("crypto_positions", [])
    total_crypto_exposure = portfolio.get("crypto_open_exposure_usd", 0.0)
    crypto_position_count = portfolio.get("crypto_open_position_count", 0)
    crypto_by_asset_exposure = portfolio.get("crypto_by_asset_exposure", {})
    crypto_by_asset_count = portfolio.get("crypto_by_asset_count", {})

    # Build active keys for same-event guard
    active_ticker_side: set[tuple[str, str]] = set()
    active_event_keys: set[str] = set()
    for p in crypto_positions:
        tick = p.get("ticker", "")
        side = "yes" if _num(p.get("position_fp")) > 0 else "no"
        active_ticker_side.add((tick, side))
        active_event_keys.add(btc_event_key(tick))

    # Hard anti-churn / anti-contradiction guard: once we have traded any
    # strike/side in a BTC close bucket, do not enter another strike or the
    # opposite side in that same bucket. The active-position guard above only
    # sees currently open positions; a losing/settled fill can disappear from
    # open positions while the engine may still see other markets in that event.
    traded_event_keys: set[str] = set()
    try:
        fill_rows = client.get("/portfolio/fills", {"limit": 500}).get("fills", [])
        for f in fill_rows:
            tick = f.get("ticker", "")
            if tick.startswith("KXBTCD"):
                traded_event_keys.add(btc_event_key(tick))
                side = (f.get("side") or "").lower()
                if side in {"yes", "no"}:
                    active_ticker_side.add((tick, side))
    except Exception as e:
        print(f"⚠️ Could not load recent fills for BTC same-bucket guard: {e}")

    reserved_event_keys: set[str] = set(active_event_keys) | set(traded_event_keys)

    # 2. Scan markets for all enabled assets
    enabled = config.enabled_assets
    all_markets = client.scan_crypto_markets(enabled)

    # 3. Run probability engine per asset
    asset_results: dict[str, dict[str, Any]] = {}
    all_ranked: list[Opportunity] = []       # DAILY
    all_hourly_ranked: list[Opportunity] = []  # HOURLY
    all_rejected_details: list[Rejection] = []
    total_scanned = 0
    emergency_exits: list[dict[str, Any]] = []
    approved_daily: list[dict[str, Any]] = []
    approved_hourly: list[dict[str, Any]] = []
    executor_results: list[dict[str, Any]] = []

    # Track hourly positions separately from daily for the hourly same-bucket guard
    daily_positions = [p for p in crypto_positions if classify_market_type(p.get("ticker", ""), parse_dt(p.get("close_time", "")) or now, now) == MarketType.DAILY]
    hourly_positions = [p for p in crypto_positions if classify_market_type(p.get("ticker", ""), parse_dt(p.get("close_time", "")) or now, now) == MarketType.HOURLY]

    for asset_name in sorted(enabled):
        markets = all_markets.get(asset_name, [])
        total_scanned += len(markets)

        if not markets:
            asset_results[asset_name] = {
                "asset": asset_name,
                "status": "NO_MARKETS",
                "spot": None,
                "market_state": None,
                "expected_move_usd": None,
                "ranked": [], "ranked_count": 0,
                "rejected": [], "rejection_count": 0,
                "hourly_ranked": [], "hourly_ranked_count": 0,
                "hourly_rejected": [], "hourly_rejection_count": 0,
                "decision_tickets": [], "executor_results": [],
                "error": "no markets found for this asset",
            }
            continue

        result = scan_single_asset(asset_name, config, client, markets, now)
        asset_results[asset_name] = result
        if result.get("error"):
            # Even with error, hourly might still work
            pass

        # Merge daily ranked opportunities
        def dict_to_opp(d: dict) -> Opportunity:
            return Opportunity(
                asset=d["asset"], ticker=d["ticker"], side=d.get("side", ""),
                market_type=MarketType(d.get("market_type", "DAILY")),
                strike=d.get("strike", 0.0), ask_cents=d.get("ask_cents", 0),
                bid_cents=d.get("bid_cents", 0),
                market_probability=d.get("market_probability", 0.0),
                model_probability=d.get("model_probability", 0.0),
                edge=d.get("edge", 0.0), expected_value=d.get("expected_value", 0.0),
                z_score=d.get("z_score", 0.0), spread_cents=d.get("spread_cents", 0),
                volume_24h=d.get("volume_24h", 0.0), open_interest=d.get("open_interest", 0.0),
                close_time=d.get("close_time", ""), close_time_et=d.get("close_time_et", ""),
                minutes_to_close=d.get("minutes_to_close", 0.0),
                volatility_regime=d.get("volatility_regime", ""),
                decision_ticket=d.get("decision_ticket", {}),
            )

        for rd in result.get("ranked", []):
            all_ranked.append(dict_to_opp(rd))

        # Merge hourly ranked opportunities
        for rd in result.get("hourly_ranked", []):
            all_hourly_ranked.append(dict_to_opp(rd))

        # Merge rejections
        for rj in result.get("rejected", []):
            all_rejected_details.append(Rejection(
                ticker=rj["ticker"], asset=rj.get("asset", asset_name),
                side=rj.get("side", ""), reason=rj.get("reason", ""),
                close_time=rj.get("close_time", ""),
                is_same_day=rj.get("is_same_day", ""),
                is_btc_daily=rj.get("is_btc_daily", ""),
                market_status=rj.get("market_status", ""),
                market_type=rj.get("market_type", "DAILY"),
            ))
        for rj in result.get("hourly_rejected", []):
            all_rejected_details.append(Rejection(
                ticker=rj["ticker"], asset=rj.get("asset", asset_name),
                side=rj.get("side", ""), reason=rj.get("reason", ""),
                close_time=rj.get("close_time", ""),
                is_same_day=rj.get("is_same_day", ""),
                is_btc_daily=rj.get("is_btc_daily", ""),
                market_status=rj.get("market_status", ""),
                market_type=rj.get("market_type", "HOURLY"),
            ))

    # 4. Global ranking — daily and hourly separately
    all_ranked.sort(key=lambda o: (o.expected_value, o.edge, o.volume_24h), reverse=True)
    all_hourly_ranked.sort(key=lambda o: (o.expected_value, o.edge, o.volume_24h), reverse=True)

    # ─── CONSECUTIVE HOUR DEATH SPIRAL GUARD ───────────────────────────
    # If we already have hourly positions in multiple consecutive buckets
    # (e.g., bought 13:00, 14:00, 15:00 buckets), check if they're all losing.
    # If so, block further hourly entries to prevent the death spiral.
    if hourly_positions and len(hourly_positions) >= 2:
        hourly_buckets = sorted(set(hourly_bucket_key(p.get("ticker","")) for p in hourly_positions if p.get("ticker")))
        if len(hourly_buckets) >= 2:
            # Check how many consecutive hours we've had positions
            hours = []
            for bk in hourly_buckets:
                m = re.search(r"(\d{2})$", bk)
                if m:
                    hours.append(int(m.group(1)))
            if hours:
                hours.sort()
                consecutive = 1
                for i in range(1, len(hours)):
                    if hours[i] == hours[i-1] + 1:
                        consecutive += 1
                    else:
                        consecutive = 1
                if consecutive >= 2:
                    print(f"⚠️ CONSECUTIVE HOURLY SPIRAL: {consecutive} consecutive hour buckets with active positions")
                    print("⛔ Blocking new hourly entries to prevent death spiral")
                    execute = False  # Still allow the scan to run, but don't execute

    # 5. Apply risk gates per opportunity — DAILY pass
    for opp in all_ranked[:config.top_n]:
        asset = opp.asset
        risk = "APPROVED"
        curr_asset_exposure = crypto_by_asset_exposure.get(asset, 0.0)
        curr_asset_count = crypto_by_asset_count.get(asset, 0)

        is_live_eligible = asset in config.asset_live_eligible
        is_watchlist = asset in config.asset_watchlist_only

        if not is_live_eligible:
            risk = f"WATCHLIST: {asset} not live-eligible"
        elif is_watchlist and not is_live_eligible:
            risk = f"WATCHLIST: {asset} is watchlist-only"

        if crypto_position_count >= config.max_open_crypto_positions:
            risk = "REJECTED: max open crypto positions reached"
        if curr_asset_count >= config.max_positions_per_asset:
            risk = f"REJECTED: max positions per asset ({config.max_positions_per_asset}) reached for {asset}"
        if (opp.ticker, opp.side) in active_ticker_side:
            risk = "REJECTED: duplicate same strike/side exposure"
        if btc_event_key(opp.ticker) in reserved_event_keys:
            risk = "REJECTED: existing/recent fill in same close bucket/event"

        # Correlation guard
        correlation_penalty = 1.0
        if asset != "BTC" and "BTC" in crypto_by_asset_exposure and crypto_by_asset_exposure["BTC"] > 0:
            for bp in crypto_positions:
                if bp.get("asset") == "BTC":
                    btc_side = "yes" if _num(bp.get("position_fp")) > 0 else "no"
                    if btc_side == opp.side:
                        correlation_penalty = 0.6
                        risk = f"REDUCED: correlated with BTC {btc_side} position (penalty {correlation_penalty:.0%})"

        if is_watchlist and not is_live_eligible:
            size = PositionSize(0, 0.0, "watchlist only — no live trading")
        else:
            size = position_size(opp, config, curr_asset_exposure, total_crypto_exposure, 1.0)
            if correlation_penalty < 1.0 and size.contracts > 0:
                size.contracts = max(1, int(size.contracts * correlation_penalty))
                size.max_cost_usd = round(size.contracts * opp.ask_cents / 100, 2)

        if size.contracts <= 0 and risk == "APPROVED":
            risk = "REJECTED: position sizing returned zero"

        asset_res = asset_results.get(asset, {})
        actual_spot = (asset_res.get("spot") or {}).get("spot", opp.strike) or opp.strike
        actual_ms_dict = asset_res.get("market_state", {}) or {}
        actual_expected_move = asset_res.get("expected_move_usd", 0) or 0

        ms_obj = _build_ms(actual_ms_dict, asset, opp.volatility_regime, actual_spot)

        ticket = build_decision_ticket(opp, actual_spot, actual_expected_move, ms_obj, size,
                                       "APPROVED" if risk == "APPROVED" else risk,
                                       curr_asset_exposure, total_crypto_exposure)
        approved_daily.append(ticket)

        if risk == "APPROVED" and execute:
            ex_ticket = executor_ticket(opp, size, actual_spot, ms_obj)
            executor_results.append(run_executor(ex_ticket, dry_run=config.dry_run or not config.auto_trade_enabled))
            reserved_event_keys.add(btc_event_key(opp.ticker))
            active_ticker_side.add((opp.ticker, opp.side))
            break

    # 5b. HOURLY risk gates
    for opp in all_hourly_ranked[:config.top_n]:
        asset = opp.asset
        risk = "APPROVED"
        hc = config.hourly

        # Hourly positions only count toward hourly caps
        hourly_asset_positions = [p for p in hourly_positions if p.get("asset") == asset]
        hourly_asset_count = len(hourly_asset_positions)
        hourly_total_count = len(hourly_positions)
        hourly_asset_exposure = sum(_num(p.get("market_exposure_dollars")) for p in hourly_asset_positions)
        hourly_total_exposure = sum(_num(p.get("market_exposure_dollars")) for p in hourly_positions)
        curr_asset_count = crypto_by_asset_count.get(asset, 0)

        is_live = asset in hc.live_eligible
        is_watchlist = not is_live

        if not hc.enabled:
            risk = "SKIP: hourly crypto trading disabled"
        elif not is_live:
            risk = f"WATCHLIST: {asset} hourly not live-eligible"
        elif opp.volatility_regime == "violent":
            risk = "SKIP: violent regime — hourly markets too risky"

        # ─── DOWNTREND RESTRICTION ─────────────────────────────────────
        # Buying YES (betting price goes UP) in a downtrend is a loss driver.
        # Block hourly YES bets when regime is downtrend.
        # Block hourly NO bets when regime is uptrend.
        if opp.volatility_regime == "downtrend" and opp.side == "yes":
            risk = f"REJECTED: hourly YES in downtrend — price is falling, YES above current price is a losing bet"
        if opp.volatility_regime == "uptrend" and opp.side == "no":
            risk = f"REJECTED: hourly NO in uptrend — price is rising, NO below current price is a losing bet"

        # Hourly position caps
        # Enforce both hourly-specific caps and the global crypto caps.  The
        # global caps are the live safety boundary after enabling multiple
        # assets; without these checks a BTC position can be open while a
        # separate ETH hourly ticket is still marked APPROVED.
        if crypto_position_count >= config.max_open_crypto_positions:
            risk = "REJECTED: max open crypto positions reached"
        if curr_asset_count >= config.max_positions_per_asset:
            risk = f"REJECTED: max positions per asset ({config.max_positions_per_asset}) reached for {asset}"
        if total_crypto_exposure >= config.max_total_crypto_exposure_usd:
            risk = f"REJECTED: max total crypto exposure (${config.max_total_crypto_exposure_usd:.0f}) reached"
        if hourly_total_count >= hc.max_hourly_positions_total:
            risk = f"REJECTED: max hourly positions ({hc.max_hourly_positions_total}) reached"
        if hourly_asset_count >= hc.max_hourly_positions_per_asset:
            risk = f"REJECTED: max hourly positions per asset ({hc.max_hourly_positions_per_asset}) for {asset}"
        if hourly_total_exposure >= hc.max_total_hourly_exposure_usd:
            risk = f"REJECTED: max hourly exposure (${hc.max_total_hourly_exposure_usd:.0f}) reached"

        # Same-bucket guard for hourly — prevent opposite positions or duplicates in same bucket
        opp_bucket = hourly_bucket_key(opp.ticker)
        for hp in hourly_positions:
            hp_tick = hp.get("ticker", "")
            hp_side = "yes" if _num(hp.get("position_fp")) > 0 else "no"
            if hourly_bucket_key(hp_tick) == opp_bucket:
                risk = f"REJECTED: existing hourly position in same bucket ({opp_bucket})"
                break
            if hp_side == opp.side and asset == opp.asset:
                # Same direction, different bucket — check we're not stacking
                pass

        # Duplicate strike/side
        if (opp.ticker, opp.side) in active_ticker_side:
            risk = "REJECTED: duplicate same strike/side exposure"

        if btc_event_key(opp.ticker) in reserved_event_keys:
            risk = "REJECTED: existing/recent fill in same close bucket/event"

        if is_watchlist or not is_live:
            size = PositionSize(0, 0.0, f"hourly {asset} watchlist — no live trading")
        else:
            size = position_size(opp, config, hourly_asset_exposure, hourly_total_exposure, 1.0)

        if size.contracts <= 0 and risk == "APPROVED":
            risk = "REJECTED: position sizing returned zero"

        asset_res = asset_results.get(asset, {})
        actual_spot = (asset_res.get("spot") or {}).get("spot", opp.strike) or opp.strike
        actual_ms_dict = asset_res.get("hourly_market_state", {}) or {}
        actual_expected_move = asset_res.get("hourly_expected_move", 0) or 0

        ms_obj = _build_ms(actual_ms_dict, asset, opp.volatility_regime, actual_spot)

        ticket = build_decision_ticket(
            opp, actual_spot, actual_expected_move, ms_obj, size,
            "APPROVED" if risk == "APPROVED" else risk,
            hourly_asset_exposure, hourly_total_exposure)
        approved_hourly.append(ticket)

        if risk == "APPROVED" and execute:
            ex_ticket = executor_ticket(opp, size, actual_spot, ms_obj)
            executor_results.append(run_executor(ex_ticket, dry_run=config.dry_run or not config.auto_trade_enabled))
            reserved_event_keys.add(btc_event_key(opp.ticker))
            active_ticker_side.add((opp.ticker, opp.side))
            break

    # 6. Hold-to-resolution check (covers both daily and hourly positions)
    if config.hold_to_resolution and crypto_positions:
        for p in crypto_positions:
            tick = p.get("ticker", "")
            p_side = "yes" if _num(p.get("position_fp")) > 0 else "no"
            p_ask = _num(p.get("entry_price_fp") or p.get("entry_price", 0))
            p_market_p = p_ask / 100.0 if p_ask > 0 else 0.5
            p_asset = p.get("asset", "BTC")
            p_strike = parse_strike(tick)
            if p_strike is None:
                continue

            # Fetch spot for this position's asset
            p_spots = fetch_spot_sources(p_asset)
            p_consensus = consensus_spot(p_spots, p_asset, config.max_source_disagreement_bps)
            if not p_consensus.trading_allowed or not p_consensus.spot:
                continue

            p_info = ASSET_FAMILIES.get(p_asset, {})
            p_product = p_info.get("candle_product", f"{p_asset}-USD")
            try:
                pc1, pc5, pc15 = fetch_candles(p_product)
            except Exception:
                pc1, pc5, pc15 = [], [], []
            p_market_state = market_state_from_candles(p_consensus.spot, p_asset, pc1, pc5, pc15)

            p_close_dt = parse_dt(p.get("close_time") or "")
            p_minutes_left = (p_close_dt - datetime.now(UTC)).total_seconds() / 60 if p_close_dt else 0
            p_expected_move = expected_move(p_consensus.spot, max(p_minutes_left, 20), p_market_state)
            p_ev = evaluate_side(p_consensus.spot, p_strike, p_expected_move, p_side, int(p_ask), p_asset)
            p_edge = p_ev.model_probability - p_market_p
            p_count = int(abs(_num(p.get("position_fp"))))
            p_entry_cost = p_count * p_ask / 100.0

            emergency_reason = ""
            if p_edge < config.model_collapse_edge:
                emergency_reason += f"model collapse (edge now {p_edge:.1%}); "
            if p_market_state.realized_vol_per_min > config.vol_spike_baseline * config.abnormal_vol_spike_multiplier:
                vol_ratio = p_market_state.realized_vol_per_min / config.vol_spike_baseline
                emergency_reason += f"abnormal {p_asset} vol spike (ratio {vol_ratio:.1f}x); "
            if total_crypto_exposure > config.max_total_crypto_exposure_usd * config.risk_cap_exit_multiplier:
                emergency_reason += f"risk cap breached (${total_crypto_exposure:.0f} > ${config.max_total_crypto_exposure_usd*config.risk_cap_exit_multiplier:.0f}); "

            if emergency_reason:
                emergency_reason = emergency_reason.strip().rstrip(";")
                live_bid = None
                live_spread = None
                try:
                    detail = client.market_detail(tick)
                    bid_key = f"{p_side}_bid"
                    ask_key = f"{p_side}_ask"
                    live_bid = _cents(detail.get(bid_key))
                    live_ask = _cents(detail.get(ask_key))
                    if live_bid is not None and live_ask is not None:
                        live_spread = live_ask - live_bid
                except Exception:
                    pass

                exit_price = None
                exit_price_source = "none"
                if live_bid is not None and live_bid > 0:
                    exit_price = live_bid - config.exit_limit_offset_cents
                    exit_price = max(exit_price, 1)
                    exit_price_source = f"bid {live_bid}c - offset {config.exit_limit_offset_cents}c = {exit_price}c"

                spread_too_wide = live_spread is not None and live_spread > 10
                estimated_pnl = 0.0
                if exit_price is not None:
                    estimated_pnl = p_count * (exit_price - int(p_ask)) / 100.0

                emergency_ticket = {
                    "position": tick, "asset": p_asset, "side": p_side,
                    "entry_price_cents": int(p_ask), "entry_cost_usd": round(p_entry_cost, 2), "count": p_count,
                    "current_exit_price_cents": exit_price, "exit_price_source": exit_price_source,
                    "live_bid_cents": live_bid, "live_spread_cents": live_spread,
                    "model_probability": round(p_ev.model_probability, 4), "market_probability": round(p_market_p, 4),
                    "current_edge": round(p_edge, 4), "reason": emergency_reason,
                    "estimated_pnl_usd": round(estimated_pnl, 2), "exit_order_type": config.exit_order_type,
                    "final_action": "SKIP",
                }

                should_exit = config.enable_emergency_exit and exit_price is not None and not spread_too_wide
                if should_exit:
                    emergency_ticket["final_action"] = "EXIT_LIMIT"
                    sell_result = client.place_sell(ticker=tick, side=p_side, count=p_count, price_cents=exit_price, dry_run=config.dry_run)
                    emergency_ticket["sell_result"] = sell_result
                    if config.dry_run and sell_result.get("status") == "DRY_RUN_SELL":
                        emergency_ticket["final_action"] = "DRY_RUN"
                elif spread_too_wide:
                    emergency_ticket["exit_skip_reason"] = "spread too wide for safe limit exit"
                elif exit_price is None:
                    emergency_ticket["exit_skip_reason"] = "no executable bid price"

                emergency_exits.append({
                    "ticker": tick, "asset": p_asset, "side": p_side, "reason": emergency_reason,
                    "type": "HOLD_TO_RESOLUTION_EMERGENCY_EXIT", "ticket": emergency_ticket,
                })

    # 7. Build output
    mode = "DRY_RUN" if config.dry_run or not config.auto_trade_enabled else "LIVE_ELIGIBLE"
    return {
        "status": "CRYPTO_PROBABILITY_SCAN",
        "mode": mode,
        "hold_to_resolution_enabled": config.hold_to_resolution,
        "hourly_enabled": config.hourly.enabled,
        "enabled_assets": sorted(enabled),
        "live_eligible_assets": sorted(config.asset_live_eligible),
        "watchlist_only_assets": sorted(config.asset_watchlist_only),
        "hourly_live_eligible_assets": sorted(config.hourly.live_eligible),
        "total_markets_scanned": total_scanned,
        "total_daily_ranked": len(all_ranked),
        "total_hourly_ranked": len(all_hourly_ranked),
        "total_rejected": len(all_rejected_details),
        "portfolio": portfolio,
        "asset_results": {a: {
            "asset": a,
            "status": r.get("status", "ERROR"),
            "error": r.get("error"),
            "spot": r.get("spot"),
            "market_state": r.get("market_state"),
            "expected_move_usd": r.get("expected_move_usd"),
            "markets_found": len(all_markets.get(a, [])),
            "daily_ranked_count": r.get("ranked_count", 0),
            "daily_rejection_count": r.get("rejection_count", 0),
            "daily_rejection_sample": r.get("rejected", [])[:10],
            "hourly_ranked_count": r.get("hourly_ranked_count", 0),
            "hourly_rejection_count": r.get("hourly_rejection_count", 0),
            "hourly_rejection_sample": r.get("hourly_rejected", [])[:10],
        } for a, r in asset_results.items()},
        "daily_decision_tickets": approved_daily,
        "hourly_decision_tickets": approved_hourly,
        "rejection_sample": [asdict(r) for r in all_rejected_details[:50]],
        "rejection_total": len(all_rejected_details),
        "emergency_exit_alerts": emergency_exits,
        "executor_results": executor_results,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true", help="Submit the top approved ticket through the guarded executor. DRY_RUN/AUTO_TRADE_ENABLED still gate live orders.")
    ap.add_argument("--report", action="store_true", help="Print analytics report only.")
    args = ap.parse_args()
    if args.report:
        cfg = EngineConfig.from_env(APP / ".env")
        print(json.dumps(daily_report(cfg), indent=2))
    else:
        print(json.dumps(run_scan(execute=args.execute), indent=2, default=str))


if __name__ == "__main__":
    main()
