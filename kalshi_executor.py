#!/usr/bin/env python3
"""
Kalshi guarded autopilot executor.

Accepts exactly one JSON trade ticket, validates hard risk/data rules, logs every
outcome, prints a Telegram-ready summary, and only places a live production
LIMIT order when ALL of these are true:

  KALSHI_ENV=production
  AUTO_TRADE_ENABLED=true
  DRY_RUN=false

Production endpoint defaults to:
  https://external-api.kalshi.com/trade-api/v2

Required production env vars:
  KALSHI_PROD_API_KEY_ID
  KALSHI_PROD_PRIVATE_KEY_PATH

Usage:
  python kalshi_executor.py '{"ticker":"KX...", ...}'
  python kalshi_executor.py --ticket ticket.json
  echo '{"ticker":"KX...", ...}' | python kalshi_executor.py
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

APP_DIR = Path(__file__).resolve().parent
ENV_PATH = APP_DIR / ".env"
TRADES_CSV = APP_DIR / "trades.csv"
REJECTED_CSV = APP_DIR / "rejected_trades.csv"
ET = ZoneInfo("America/New_York") if ZoneInfo else timezone(timedelta(hours=-5))
API_PREFIX = "/trade-api/v2"

REQUIRED_FIELDS = [
    "ticker",
    "category",
    "action",
    "side",
    "count",
    "limit_price_cents",
    "max_cost_usd",
    "expected_edge_percent",
    "reason",
    "source_urls",
    "timestamp_et",
]

TRADE_HEADERS = [
    "run_id",
    "logged_at_et",
    "status",
    "mode",
    "executor_result",
    "client_order_id",
    "ticker",
    "category",
    "action",
    "side",
    "count",
    "limit_price_cents",
    "max_cost_usd",
    "expected_edge_percent",
    "volume_usd",
    "reason",
    "risk",
    "source_urls",
    "timestamp_et",
    "final_order_payload_json",
    "rule_check_json",
    "raw_ticket_json",
]

REJECTED_HEADERS = [
    "run_id",
    "logged_at_et",
    "status",
    "mode",
    "ticker",
    "category",
    "action",
    "side",
    "count",
    "limit_price_cents",
    "max_cost_usd",
    "expected_edge_percent",
    "volume_usd",
    "rejection_reasons",
    "source_urls",
    "timestamp_et",
    "raw_ticket_json",
]


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        # Executor .env is the locked source of truth for autopilot settings.
        # Override inherited shell/session variables so stale credential paths or
        # risk values cannot bypass or break the configured executor policy.
        os.environ[key] = value


def env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, str(default))))
    except Exception:
        return default


def env_set(name: str) -> set[str]:
    return {x.strip().lower() for x in os.getenv(name, "").split(",") if x.strip()}


def now_et() -> datetime:
    return datetime.now(tz=ET)


def iso_et(dt: datetime | None = None) -> str:
    return (dt or now_et()).isoformat(timespec="seconds")


def balance_recovery_floor_active() -> bool:
    """Opportunity mode automatically falls back to strict recovery below a cash floor."""
    if not env_bool("OPPORTUNITY_MODE", False):
        return False
    floor = env_float("BALANCE_RECOVERY_FLOOR_USD", -1)
    cash = env_float("CURRENT_CASH_USD", -1)
    return floor > 0 and 0 <= cash < floor


def mode_label() -> str:
    env = os.getenv("KALSHI_ENV", "demo").strip().lower()
    auto = env_bool("AUTO_TRADE_ENABLED", False)
    dry = env_bool("DRY_RUN", True)
    suffix = ""
    if balance_recovery_floor_active():
        suffix = " / STRICT RECOVERY FLOOR"
    elif env_bool("OPPORTUNITY_MODE", False):
        suffix = " / OPPORTUNITY MODE"
    elif env_bool("RECOVERY_MODE", False):
        suffix = " / RECOVERY MODE"
    if env == "production" and auto and not dry:
        return "REAL PRODUCTION AUTOPILOT" + suffix
    if env == "production" and dry:
        return "PRODUCTION DRY RUN" + suffix
    return "DEMO/SAFE MODE" + suffix


def ensure_csv(path: Path, headers: List[str]) -> None:
    if not path.exists() or path.stat().st_size == 0:
        with path.open("w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=headers).writeheader()


def read_json_ticket(args: argparse.Namespace) -> Dict[str, Any]:
    if args.ticket:
        text = Path(args.ticket).read_text(encoding="utf-8")
    elif args.json:
        text = args.json
    else:
        text = sys.stdin.read()
    try:
        ticket = json.loads(text)
    except json.JSONDecodeError as e:
        raise SystemExit(f"REJECTED: invalid JSON ticket: {e}")
    if not isinstance(ticket, dict):
        raise SystemExit("REJECTED: ticket must be a JSON object")
    return ticket


def parse_timestamp_et(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ET)
        return dt.astimezone(ET)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %I:%M %p", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=ET)
        except Exception:
            continue
    return None


def as_float(value: Any, default: float = -1.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def as_int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except Exception:
        try:
            return int(float(value))
        except Exception:
            return default


def normalize_urls(value: Any) -> List[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    urls: List[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        u = item.strip()
        if not u:
            continue
        parsed = urlparse(u)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            urls.append(u)
    return urls


def append_csv(path: Path, headers: List[str], row: Dict[str, Any]) -> None:
    ensure_csv(path, headers)
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        writer.writerow({h: row.get(h, "") for h in headers})


def read_trade_rows() -> List[Dict[str, str]]:
    ensure_csv(TRADES_CSV, TRADE_HEADERS)
    with TRADES_CSV.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _row_raw_ticket(row: Dict[str, str]) -> Dict[str, Any]:
    try:
        raw = row.get("raw_ticket_json", "")
        parsed = json.loads(raw) if raw else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _row_action(row: Dict[str, str]) -> str:
    raw = _row_raw_ticket(row)
    # Prefer raw_ticket_json because older CSV rows can be column-shifted by
    # multiline executor summaries. Fall back to the CSV action column.
    return str(raw.get("action", row.get("action", ""))).strip().lower()


def today_live_trade_count(rows: List[Dict[str, str]], action_filter: str = "buy") -> int:
    today = now_et().date()
    count = 0
    for r in rows:
        if r.get("status") != "PLACED":
            continue
        if action_filter and _row_action(r) != action_filter:
            continue
        dt = parse_timestamp_et(r.get("logged_at_et"))
        if dt and dt.date() == today:
            count += 1
    return count


def placed_trade_count_since(rows: List[Dict[str, str]], hours: float, action_filter: str = "buy") -> int:
    cutoff = now_et() - timedelta(hours=max(0.0, hours))
    count = 0
    for r in rows:
        if r.get("status") != "PLACED":
            continue
        if action_filter and _row_action(r) != action_filter:
            continue
        dt = parse_timestamp_et(r.get("logged_at_et"))
        if dt and dt >= cutoff:
            count += 1
    return count


def cleanup_sell_count_since(rows: List[Dict[str, str]], hours: float) -> int:
    cutoff = now_et() - timedelta(hours=max(0.0, hours))
    cleanup_codes = {"STALL_EXIT", "EDGE_DECAY", "CATALYST_DECAY", "TIME_DECAY", "ROTATION", "LEGACY_CLEANUP"}
    count = 0
    for r in rows:
        if r.get("status") != "PLACED":
            continue
        dt = parse_timestamp_et(r.get("logged_at_et"))
        if not dt or dt < cutoff:
            continue
        raw = _row_raw_ticket(r)
        action = _row_action(r)
        if action != "sell":
            continue
        code = str(raw.get("exit_reason", raw.get("exit_reason_code", ""))).strip().upper()
        if code in cleanup_codes:
            count += 1
    return count


def latest_placed_trade_at(rows: List[Dict[str, str]], action_filter: str = "buy") -> datetime | None:
    latest: datetime | None = None
    for r in rows:
        if r.get("status") != "PLACED":
            continue
        if action_filter and _row_action(r) != action_filter:
            continue
        dt = parse_timestamp_et(r.get("logged_at_et"))
        if dt and (latest is None or dt > latest):
            latest = dt
    return latest


def effective_min_edge_percent(rows: List[Dict[str, str]]) -> Tuple[float, Dict[str, Any]]:
    base_edge = env_float("MIN_EDGE_PERCENT", 3.0)
    profit_lock_enabled = env_bool("PROFIT_LOCK_ENABLED", False)
    daily_profit = env_float("CURRENT_DAILY_PROFIT_USD", 0.0)
    profit_lock_threshold = env_float("PROFIT_LOCK_DAILY_PROFIT_USD", 5.0)
    profit_lock_active = profit_lock_enabled and daily_profit >= profit_lock_threshold
    profit_lock_min_edge = env_float("PROFIT_LOCK_MIN_EDGE_PERCENT", 3.5)
    if profit_lock_active:
        base_edge = max(base_edge, profit_lock_min_edge)

    idle_hours = env_float("NO_TRADE_RELAX_AFTER_HOURS", 6)
    relaxation = env_float("EDGE_RELAXATION_PERCENT", 1.0)
    enabled = env_bool("DYNAMIC_EDGE_RELAXATION_ENABLED", False) and not profit_lock_active
    recent_trades = placed_trade_count_since(rows, idle_hours)
    relaxed = enabled and recent_trades == 0
    effective = max(0.0, base_edge - relaxation) if relaxed else base_edge
    return effective, {
        "base_min_edge_percent": env_float("MIN_EDGE_PERCENT", 3.0),
        "effective_min_edge_percent": effective,
        "profit_lock_enabled": profit_lock_enabled,
        "current_daily_profit_usd": daily_profit,
        "profit_lock_daily_profit_usd": profit_lock_threshold,
        "profit_lock_active": profit_lock_active,
        "profit_lock_min_edge_percent": profit_lock_min_edge,
        "dynamic_edge_relaxation_enabled": enabled,
        "edge_relaxation_percent": relaxation,
        "no_trade_relax_after_hours": idle_hours,
        "placed_trades_in_relax_window": recent_trades,
        "edge_relaxed_due_to_idle": relaxed,
    }


def effective_max_open_exposure_usd() -> Tuple[float, Dict[str, Any]]:
    static_cap = env_float("MAX_TOTAL_OPEN_EXPOSURE_USD", 50)
    strict_floor_active = balance_recovery_floor_active()
    if strict_floor_active:
        static_cap = env_float("STRICT_RECOVERY_MAX_TOTAL_OPEN_EXPOSURE_USD", min(static_cap, 45))
    pct = env_float("MAX_TOTAL_OPEN_EXPOSURE_PCT", -1)
    portfolio_value = env_float("CURRENT_PORTFOLIO_VALUE_USD", -1)
    use_pct = pct > 0 and portfolio_value >= 0 and not strict_floor_active
    effective_cap = round(portfolio_value * pct / 100.0, 2) if use_pct else static_cap
    return effective_cap, {
        "max_total_open_exposure_static_usd": static_cap,
        "max_total_open_exposure_pct": pct if pct > 0 and not strict_floor_active else None,
        "current_portfolio_value_usd": portfolio_value if portfolio_value >= 0 else None,
        "current_cash_usd": env_float("CURRENT_CASH_USD", -1),
        "balance_recovery_floor_usd": env_float("BALANCE_RECOVERY_FLOOR_USD", -1),
        "strict_recovery_floor_active": strict_floor_active,
        "effective_max_total_open_exposure_usd": effective_cap,
        "exposure_cap_uses_portfolio_pct": use_pct,
    }


def local_open_exposure(rows: List[Dict[str, str]]) -> float:
    exposure = 0.0
    for r in rows:
        if r.get("status") == "PLACED":
            exposure += as_float(r.get("max_cost_usd"), 0.0)
    return exposure


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def parse_spread_cents(ticket: Dict[str, Any]) -> float:
    spread = as_float(ticket.get("spread_cents", ticket.get("bid_ask_spread_cents", -1)), -1)
    if spread >= 0:
        return spread
    bid = as_float(ticket.get("best_bid_cents", ticket.get("bid_cents", -1)), -1)
    ask = as_float(ticket.get("best_ask_cents", ticket.get("ask_cents", -1)), -1)
    if bid >= 0 and ask >= 0:
        return abs(ask - bid)
    return -1


def volatility_clarity_points(ticket: Dict[str, Any]) -> Tuple[float, bool]:
    raw = ticket.get("volatility_clarity_score", ticket.get("volatility_clarity_points", None))
    if raw is not None:
        value = as_float(raw, -1)
        if value >= 0:
            return clamp(value, 0, 15), True
    raw_pct = ticket.get("volatility_clarity_percent", None)
    if raw_pct is not None:
        value = as_float(raw_pct, -1)
        if value >= 0:
            return clamp(value, 0, 100) * 0.15, True
    label = str(ticket.get("volatility_clarity", ticket.get("volatility_state", ""))).strip().lower()
    mapping = {
        "clear": 15.0,
        "very_clear": 15.0,
        "directional": 13.0,
        "stable": 12.0,
        "moderate": 9.0,
        "mixed": 7.0,
        "noisy": 2.0,
        "unclear": 0.0,
    }
    if label in mapping:
        return mapping[label], True
    return 0.0, False


def opportunity_score(ticket: Dict[str, Any], hours_to_close: float) -> Tuple[float, Dict[str, Any], List[str]]:
    """Score buy candidates on the user's 100-point quality rubric."""
    issues: List[str] = []
    edge = as_float(ticket.get("expected_edge_percent"), -1)
    volume = as_float(ticket.get("volume_usd", ticket.get("volume_24h_usd", -1)), -1)
    min_edge = env_float("MIN_EDGE_PERCENT", 2.5)
    high_edge = max(env_float("TARGET_EDGE_PERCENT_HIGH", 5.0), min_edge + 0.01)
    min_volume = env_float("MIN_VOLUME_USD", 1500)
    high_volume = max(env_float("OPPORTUNITY_SCORE_HIGH_VOLUME_USD", 10000), min_volume + 1)

    edge_points = 0.0 if edge < 0 else clamp(edge / high_edge, 0, 1) * 30.0
    if volume < 0:
        liquidity_points = 0.0
        issues.append("opportunity score missing volume")
    else:
        # Minimum acceptable liquidity gets partial credit; very liquid markets max out the bucket.
        liquidity_points = 10.0 + clamp((volume - min_volume) / (high_volume - min_volume), 0, 1) * 15.0
    time_points = 0.0 if hours_to_close < 0 else clamp((24.0 - hours_to_close) / 24.0, 0, 1) * 20.0
    clarity_points, has_clarity = volatility_clarity_points(ticket)
    if not has_clarity:
        issues.append("opportunity score missing volatility clarity")
    spread = parse_spread_cents(ticket)
    if spread < 0:
        spread_points = 0.0
        issues.append("opportunity score missing bid/ask spread")
    else:
        spread_points = clamp((5.0 - spread) / 4.0, 0, 1) * 10.0 if spread > 1 else 10.0

    components = {
        "edge_strength_points": round(edge_points, 2),
        "liquidity_points": round(liquidity_points, 2),
        "time_to_expiry_points": round(time_points, 2),
        "volatility_clarity_points": round(clarity_points, 2),
        "spread_tightness_points": round(spread_points, 2),
        "spread_cents": spread if spread >= 0 else None,
    }
    score = sum(float(v) for k, v in components.items() if k.endswith("_points"))
    return round(score, 2), components, issues


def entry_timing_reasons(ticket: Dict[str, Any], score: float | None = None) -> List[str]:
    """Reject chasing, except high-score reduced-size or valid retracement entries."""
    if not env_bool("ENTRY_TIMING_FILTER_ENABLED", False):
        return []
    action = str(ticket.get("action", "")).strip().lower()
    if action != "buy":
        return []

    state = str(ticket.get("price_movement_state", ticket.get("entry_timing", ""))).strip().lower()
    move15 = as_float(ticket.get("price_move_15m_percent", -999), -999)
    move30 = as_float(ticket.get("price_move_30m_percent", -999), -999)
    has_move = move15 != -999 or move30 != -999
    threshold = env_float("ENTRY_TIMING_LARGE_MOVE_PERCENT", 4.0)
    moved_in_direction = bool(ticket.get("price_moved_in_trade_direction", ticket.get("moved_in_trade_direction", False)))
    strongest = max(abs(move15) if move15 != -999 else 0.0, abs(move30) if move30 != -999 else 0.0)

    pullback_cents = as_float(ticket.get("pullback_cents", ticket.get("retracement_cents", -1)), -1)
    min_pullback = env_float("LATE_ENTRY_PULLBACK_MIN_CENTS", 2)
    max_pullback = env_float("LATE_ENTRY_PULLBACK_MAX_CENTS", 4)
    retracement_state = state in {"pullback", "retracement", "retraced", "pullback_entry"}
    if retracement_state or pullback_cents >= 0:
        if min_pullback <= pullback_cents <= max_pullback:
            return []
        return [f"entry timing filter: pullback {pullback_cents:.2f}c outside allowed {min_pullback:.0f}-{max_pullback:.0f}c retracement window"]

    high_score_threshold = env_float("HIGH_SCORE_REDUCED_ENTRY_SCORE", 85)
    reduced_fraction = env_float("HIGH_SCORE_LATE_ENTRY_SIZE_FRACTION", 0.5)
    max_reduced_cost = env_float("MAX_ORDER_COST_USD", 3) * reduced_fraction
    max_cost = as_float(ticket.get("max_cost_usd", -1), -1)
    high_score_reduced_size_ok = score is not None and score >= high_score_threshold and 0 <= max_cost <= max_reduced_cost + 0.01

    late_state = state in {"late", "already_moved", "chasing", "strong_in_direction", "extended"}
    large_directional_move = moved_in_direction and strongest >= threshold
    if late_state or large_directional_move:
        if high_score_reduced_size_ok:
            return []
        if score is not None and score >= high_score_threshold:
            return [f"entry timing filter: score >= {high_score_threshold:.0f} but max_cost ${max_cost:.2f} exceeds reduced-size cap ${max_reduced_cost:.2f}"]
        if late_state:
            return ["entry timing filter: price already moved strongly in trade direction; track for 2-4c pullback"]
        return [f"entry timing filter: recent move {strongest:.2f}% >= {threshold:.2f}% in trade direction; track for 2-4c pullback"]

    if not has_move and state not in {"just_started", "early", "flat_mispriced", "stable_mispriced", "stable", "flat", "pre_breakout", "pre-breakout", "building_pressure", "pressure"}:
        return ["entry timing filter: missing 15-30m price movement/timing state"]
    return []


def pre_move_signal(ticket: Dict[str, Any], score: float | None) -> Tuple[bool, str, Dict[str, Any], List[str]]:
    """Detect preferred early entries before the market breaks out."""
    if not env_bool("PRE_MOVE_DETECTION_ENABLED", False) or str(ticket.get("action", "")).lower() != "buy":
        return False, "", {}, []
    issues: List[str] = []
    state = str(ticket.get("price_movement_state", ticket.get("entry_timing", ""))).strip().lower()
    move10 = as_float(ticket.get("price_move_10m_percent", -999), -999)
    move15 = as_float(ticket.get("price_move_15m_percent", -999), -999)
    move20 = as_float(ticket.get("price_move_20m_percent", -999), -999)
    strongest = max(abs(x) for x in (move10, move15, move20) if x != -999) if any(x != -999 for x in (move10, move15, move20)) else 0.0
    sharp_threshold = env_float("PRE_MOVE_MAX_SHARP_MOVE_PERCENT", 2.0)
    spread = parse_spread_cents(ticket)
    tight_spread_max = env_float("PRE_MOVE_TIGHT_SPREAD_MAX_CENTS", 2.0)
    external_favors = bool(ticket.get("external_signal_favors_outcome", ticket.get("underlying_signal_favors_outcome", False)))
    volume_increasing = bool(ticket.get("volume_increasing", False))
    spread_tightening = bool(ticket.get("spread_tightening", False))
    gradual_move = bool(ticket.get("gradual_price_movement", False)) or state in {"building_pressure", "pressure", "pre_breakout", "pre-breakout"}
    stable_state = state in {"stable", "flat", "flat_mispriced", "stable_mispriced", "pre_move", "pre-move", "pre_breakout", "pre-breakout", "building_pressure", "pressure"}
    min_score = env_float("PRE_MOVE_MIN_SCORE", 80)
    high_enough = score is not None and score >= min_score
    stable_no_sharp_move = stable_state and strongest <= sharp_threshold
    tight_spread = spread >= 0 and spread <= tight_spread_max
    pressure = gradual_move and volume_increasing and spread_tightening
    allowed = high_enough and tight_spread and external_favors and (stable_no_sharp_move or pressure)
    if not high_enough:
        issues.append(f"pre-move score below {min_score:.0f}")
    if not tight_spread:
        issues.append(f"pre-move spread not tight (spread {spread:.2f}c > {tight_spread_max:.2f}c)")
    if not external_favors:
        issues.append("pre-move external signal does not favor outcome")
    if not (stable_no_sharp_move or pressure):
        issues.append("pre-move requires stable/no sharp move or building pressure")
    label = "building_pressure/pre-breakout" if pressure else "stable_pre_move"
    details = {
        "pre_move_score_min": min_score,
        "pre_move_strongest_recent_move_percent": round(strongest, 3),
        "pre_move_max_sharp_move_percent": sharp_threshold,
        "pre_move_spread_cents": spread if spread >= 0 else None,
        "pre_move_tight_spread_max_cents": tight_spread_max,
        "external_signal_favors_outcome": external_favors,
        "gradual_price_movement": gradual_move,
        "volume_increasing": volume_increasing,
        "spread_tightening": spread_tightening,
        "building_pressure": pressure,
        "pre_move_allowed": allowed,
        "pre_move_label": label if allowed else "",
    }
    return allowed, label if allowed else "", details, issues


def normalize_order_payload(ticket: Dict[str, Any], client_order_id: str) -> Dict[str, Any]:
    """Normalize to current Kalshi order format with legacy compatibility.

    Preferred/current fields:
      outcome_side: yes/no
      book_side: bid for buy, ask for sell
      order_type: limit
      price: cents

    Legacy compatibility fields are included too because Kalshi installations and
    wrappers may still expect action/side/type/yes_price/no_price.
    """
    action = str(ticket["action"]).strip().lower()
    side = str(ticket["side"]).strip().lower()
    price = int(ticket["limit_price_cents"])
    book_side = "bid" if action == "buy" else "ask"
    payload: Dict[str, Any] = {
        "ticker": str(ticket["ticker"]).strip().upper(),
        "client_order_id": client_order_id,
        "count": int(ticket["count"]),
        "order_type": "limit",
        "type": "limit",  # legacy
        "outcome_side": side,
        "book_side": book_side,
        "price": price,
        "action": action,  # legacy
        "side": side,  # legacy
    }
    payload["yes_price" if side == "yes" else "no_price"] = price
    return payload


def validate_ticket(ticket: Dict[str, Any], rows: List[Dict[str, str]]) -> Tuple[List[str], Dict[str, Any]]:
    reasons: List[str] = []
    checks: Dict[str, Any] = {}

    action = str(ticket.get("action", "")).strip().lower()
    required_fields = REQUIRED_FIELDS
    if action == "cancel":
        required_fields = ["order_id", "ticker", "category", "action", "reason", "source_urls", "timestamp_et"]
    missing = [f for f in required_fields if f not in ticket or ticket.get(f) in (None, "", [])]
    if missing:
        reasons.append("missing required fields: " + ", ".join(missing))
    checks["required_fields_present"] = not missing

    side = str(ticket.get("side", "")).strip().lower()
    category = str(ticket.get("category", "")).strip().lower()
    ticker = str(ticket.get("ticker", "")).strip().upper()
    count = as_int(ticket.get("count"))
    price = as_int(ticket.get("limit_price_cents"))
    max_cost = as_float(ticket.get("max_cost_usd"))
    edge = as_float(ticket.get("expected_edge_percent"))
    reason = str(ticket.get("reason", "")).strip()
    source_urls = normalize_urls(ticket.get("source_urls"))
    timestamp = parse_timestamp_et(ticket.get("timestamp_et"))

    if action not in {"buy", "sell", "cancel"}:
        reasons.append("action must be buy, sell, or cancel")
    if action != "cancel" and side not in {"yes", "no"}:
        reasons.append("side must be yes or no")
    # Strict enough to reject fake/local-test tickers before any order call, but
    # broad enough for real Kalshi tickers whose first post-event segment is not
    # always YYMMMDD (examples: KXMLBNLROTY-26-JWET,
    # KXNEXTMANAGERMLB-PHI26-BAUS).  Require KX prefix plus at least two
    # hyphen-delimited uppercase/number/dot segments; dots support decimal
    # strikes such as KXBTCD-26MAY1417-T80249.99.
    if not re.fullmatch(r"KX[A-Z0-9]+(?:-[A-Z0-9.]+){2,}", ticker):
        reasons.append("ticker is invalid or not a full Kalshi market ticker")
    if action != "cancel" and count <= 0:
        reasons.append("count must be positive")

    order_type = str(ticket.get("order_type", "limit")).strip().lower()
    if action != "cancel" and order_type != "limit":
        reasons.append("market/non-limit orders are forbidden")
    checks["limit_order_only"] = action == "cancel" or (order_type == "limit" and price > 0)

    calculated_cost = round(count * price / 100.0, 2) if count > 0 and price > 0 else -1
    if max_cost >= 0 and calculated_cost >= 0 and max_cost + 0.01 < calculated_cost:
        reasons.append(f"max_cost_usd {max_cost:.2f} is lower than count*price {calculated_cost:.2f}")

    min_price = env_int("MIN_PRICE_CENTS", 15)
    max_price = env_int("MAX_PRICE_CENTS", 80)
    # Entry price bands are for new buys. Reduce-only exits must remain active
    # even when a position has moved outside the configured entry range.
    if action == "buy" and (price < min_price or price > max_price):
        reasons.append(f"price {price}c outside allowed range {min_price}-{max_price}c")
    if action == "sell" and (price < 1 or price > 99):
        reasons.append("sell exit price must be between 1c and 99c")

    base_max_order = env_float("MAX_ORDER_COST_USD", 5)
    strict_floor_active = balance_recovery_floor_active()
    max_order = base_max_order
    if strict_floor_active:
        max_order = min(base_max_order, env_float("STRICT_RECOVERY_MAX_ORDER_COST_USD", 2))
    if action == "cancel":
        order_id = str(ticket.get("order_id", "")).strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", order_id):
            reasons.append("cancel action requires a valid order_id")
        checks["cancel_order_id_present"] = bool(order_id)
    elif max_cost < 0:
        reasons.append("max_cost_usd must be numeric")
    elif action == "buy" and max_cost > max_order:
        reasons.append(f"max_cost_usd {max_cost:.2f} exceeds active max order cost {max_order:.2f}")

    min_edge, edge_policy = effective_min_edge_percent(rows)
    if action == "buy" and edge < min_edge:
        reasons.append(f"expected edge {edge:.2f}% below effective MIN_EDGE_PERCENT {min_edge:.2f}%")

    approval_only = env_set("APPROVAL_ONLY_CATEGORIES")
    auto_allowed = env_set("AUTO_ALLOWED_CATEGORIES")
    if action == "buy" and category in approval_only:
        reasons.append(f"category '{category}' is approval-only")
    if action == "buy" and category and auto_allowed and category not in auto_allowed and category not in approval_only:
        reasons.append(f"category '{category}' is not in AUTO_ALLOWED_CATEGORIES")
    if action == "buy" and env_bool("AVOID_TIE_MARKETS", False):
        tie_text = " ".join(str(ticket.get(k, "")) for k in ("ticker", "event_ticker", "market_title", "title", "subtitle", "reason")).upper()
        if re.search(r"(^|[-_\\s])TIE($|[-_\\s])", tie_text):
            reasons.append("TIE markets are disabled by AVOID_TIE_MARKETS=true")

    max_duration_hours = env_float("MAX_CONTRACT_DURATION_HOURS", -1)
    hours_to_close = as_float(ticket.get("hours_to_close", ticket.get("duration_hours", -1)), -1)
    close_time_raw = str(ticket.get("close_time", ticket.get("close_time_utc", ""))).strip()
    if hours_to_close < 0 and close_time_raw:
        try:
            close_dt = datetime.fromisoformat(close_time_raw.replace("Z", "+00:00"))
            if close_dt.tzinfo is None:
                close_dt = close_dt.replace(tzinfo=timezone.utc)
            hours_to_close = (close_dt.astimezone(ET) - now_et()).total_seconds() / 3600.0
        except Exception:
            hours_to_close = -1
    checks["hours_to_close"] = round(hours_to_close, 3) if hours_to_close >= 0 else None
    if max_duration_hours > 0:
        checks["max_contract_duration_hours"] = max_duration_hours
        if action in {"sell", "cancel"}:
            pass
        elif hours_to_close < 0:
            reasons.append("close_time/hours_to_close missing; cannot verify contract is under MAX_CONTRACT_DURATION_HOURS")
        elif hours_to_close > max_duration_hours:
            reasons.append(f"contract closes in {hours_to_close:.2f}h > MAX_CONTRACT_DURATION_HOURS {max_duration_hours:.2f}h")

    # User's current policy: do not auto-sell positions before resolution.
    # This blocks pre-close sell tickets generated by watchdog/rotation/TP/SL logic;
    # it does not block buy entries or canceling stale resting orders.
    if action == "sell" and env_bool("BLOCK_PRE_CLOSE_SELLS", False):
        allow_hours = env_float("PRE_CLOSE_SELL_ALLOW_HOURS", 0.0)
        checks["block_pre_close_sells"] = True
        checks["pre_close_sell_allow_hours"] = allow_hours
        if hours_to_close < 0:
            reasons.append("BLOCK_PRE_CLOSE_SELLS=true: sell rejected because close time is unknown; hold position to resolution")
        elif hours_to_close > allow_hours:
            reasons.append(f"BLOCK_PRE_CLOSE_SELLS=true: sell rejected {hours_to_close:.2f}h before close; hold position to resolution")

    max_ticket_age = env_int("MAX_TICKET_AGE_MINUTES", 15)
    if timestamp is None:
        reasons.append("timestamp_et is missing or unparseable")
    else:
        age = now_et() - timestamp
        if age < timedelta(minutes=-2):
            reasons.append("timestamp_et is in the future")
        elif age > timedelta(minutes=max_ticket_age):
            reasons.append(f"data is stale: ticket age {age.total_seconds()/60:.1f} minutes > {max_ticket_age} minutes")

    if not source_urls:
        reasons.append("source_urls missing or invalid; data considered missing")
    if not reason:
        reasons.append("reason is required")

    data_stale = bool(ticket.get("data_stale", False))
    data_uncertain = bool(ticket.get("data_uncertain", False))
    data_missing = bool(ticket.get("data_missing", False))
    data_unverifiable = bool(ticket.get("data_unverifiable", False))
    data_quality = str(ticket.get("data_quality", "fresh")).strip().lower()
    uncertainty_text = " ".join(
        str(ticket.get(k, "")) for k in ("uncertainty", "uncertainty_notes", "data_notes")
    ).lower()
    if data_stale or data_uncertain or data_missing or data_unverifiable or data_quality in {
        "stale",
        "uncertain",
        "missing",
        "conflicting",
        "unverifiable",
    }:
        reasons.append("ticket flags data as stale, uncertain, conflicting, missing, or unverifiable")
    if any(word in uncertainty_text for word in ("uncertain", "conflicting", "stale", "missing", "unverifiable")):
        reasons.append("ticket notes indicate uncertain/conflicting/stale/missing/unverifiable data")

    # Loss stop semantics:
    # - Opportunity mode uses a session loss counter reset when entering the mode.
    #   Do NOT use historical all-day realized losses from earlier modes/trades.
    # - Other modes keep their legacy daily-loss field.
    opportunity_mode = env_bool("OPPORTUNITY_MODE", False)
    current_daily_loss = env_float("CURRENT_DAILY_LOSS_USD", 0)
    session_realized_loss = env_float("SESSION_REALIZED_LOSS_USD", 0)
    daily_loss_stop_enabled = env_bool("DAILY_LOSS_STOP_ENABLED", True) or balance_recovery_floor_active()
    if opportunity_mode:
        active_loss_value = session_realized_loss
        active_max_loss = env_float("MAX_SESSION_LOSS_USD", 8)
        active_loss_source = "SESSION_REALIZED_LOSS_USD"
        active_max_loss_source = "MAX_SESSION_LOSS_USD"
        if balance_recovery_floor_active():
            strict_max = env_float("STRICT_RECOVERY_MAX_DAILY_LOSS_USD", active_max_loss)
            active_max_loss = min(active_max_loss, strict_max)
            active_max_loss_source = "min(MAX_SESSION_LOSS_USD, STRICT_RECOVERY_MAX_DAILY_LOSS_USD)"
    else:
        active_loss_value = current_daily_loss
        active_max_loss = env_float(
            "STRICT_RECOVERY_MAX_DAILY_LOSS_USD" if balance_recovery_floor_active() else "MAX_DAILY_LOSS_USD",
            25,
        )
        active_loss_source = "CURRENT_DAILY_LOSS_USD"
        active_max_loss_source = "STRICT_RECOVERY_MAX_DAILY_LOSS_USD" if balance_recovery_floor_active() else "MAX_DAILY_LOSS_USD"
    if daily_loss_stop_enabled and action == "buy":
        if active_loss_value >= active_max_loss:
            reasons.append(f"{active_loss_source} >= active loss stop {active_max_loss_source}")

    current_open_exposure_env = env_float("CURRENT_OPEN_EXPOSURE_USD", -1)
    # When fresh portfolio exposure is mirrored into .env, treat it as authoritative.
    # Adding local CSV PLACED rows would double-count historical executor entries.
    current_open_exposure = current_open_exposure_env if current_open_exposure_env >= 0 else local_open_exposure(rows)
    max_open_exposure, exposure_cap_policy = effective_max_open_exposure_usd()
    if action == "buy" and current_open_exposure >= max_open_exposure:
        reasons.append("open exposure >= effective MAX_TOTAL_OPEN_EXPOSURE cap")
    elif action == "buy" and current_open_exposure + max(0.0, max_cost) > max_open_exposure:
        reasons.append("open exposure would exceed effective MAX_TOTAL_OPEN_EXPOSURE cap")

    if action == "buy" and today_live_trade_count(rows) >= env_int("MAX_TRADES_PER_DAY", 5):
        reasons.append("daily trades >= MAX_TRADES_PER_DAY")

    trades_in_window = placed_trade_count_since(rows, env_float("ANTI_OVERTRADING_WINDOW_HOURS", 2))
    anti_overtrading_max = env_int("ANTI_OVERTRADING_MAX_TRADES_PER_WINDOW", 2)
    cooldown_hours = env_float("ANTI_OVERTRADING_COOLDOWN_HOURS", 1)
    latest_trade = latest_placed_trade_at(rows)
    cooldown_active = False
    cooldown_until = None
    if env_bool("ANTI_OVERTRADING_ENABLED", False) and action == "buy" and anti_overtrading_max > 0:
        if latest_trade:
            cooldown_until_dt = latest_trade + timedelta(hours=max(0.0, cooldown_hours))
            cooldown_until = cooldown_until_dt.isoformat(timespec="seconds")
            cooldown_active = now_et() < cooldown_until_dt
        if trades_in_window >= anti_overtrading_max and cooldown_active:
            reasons.append(f"anti-overtrading cooldown active: {trades_in_window} trades in last {env_float('ANTI_OVERTRADING_WINDOW_HOURS', 2):.1f}h; wait until {cooldown_until}")

    max_concurrent = env_int("MAX_CONCURRENT_NEW_OPPORTUNITY_TRADES", env_int("MAX_CONCURRENT_TRADES", -1))
    if env_bool("PROFIT_LOCK_ENABLED", False) and env_float("CURRENT_DAILY_PROFIT_USD", 0.0) >= env_float("PROFIT_LOCK_DAILY_PROFIT_USD", 5.0):
        locked_max_concurrent = env_int("PROFIT_LOCK_MAX_CONCURRENT_TRADES", 2)
        max_concurrent = min(max_concurrent, locked_max_concurrent) if max_concurrent > 0 else locked_max_concurrent
    current_concurrent = env_int("CURRENT_CONCURRENT_NEW_OPPORTUNITY_TRADES", -1)
    if current_concurrent < 0:
        current_concurrent = placed_trade_count_since(rows, env_float("MAX_CONTRACT_DURATION_HOURS", 24))
    if max_concurrent > 0 and action == "buy" and current_concurrent >= max_concurrent:
        reasons.append("concurrent opportunity trades >= MAX_CONCURRENT_NEW_OPPORTUNITY_TRADES")

    allow_scale_in = env_bool("ALLOW_SCALE_IN", False)
    allow_partial_hedge = env_bool("ALLOW_PARTIAL_HEDGE", False)
    allow_same_event_reentry = env_bool("ALLOW_SAME_EVENT_REENTRY", True)

    existing_position = as_float(ticket.get("existing_position_count", 0), 0)
    existing_side = str(
        ticket.get(
            "existing_position_side",
            ticket.get("current_position_side", ticket.get("existing_side", ticket.get("position_side", ""))),
        )
    ).strip().lower()
    same_side_existing = existing_position != 0 and existing_side in {"yes", "no"} and side == existing_side
    opposite_side_existing = existing_position != 0 and existing_side in {"yes", "no"} and side != existing_side
    unknown_side_existing = existing_position != 0 and existing_side not in {"yes", "no"}

    if action == "sell":
        if not same_side_existing:
            reasons.append("sell exits must be reduce-only against an existing same-side position")
        elif count > abs(existing_position):
            reasons.append("sell exit count exceeds existing same-side position")

        exit_reason = str(ticket.get("exit_reason", ticket.get("exit_reason_code", ""))).strip().upper()
        allowed_exit_reasons = {
            "TP_FAST", "TP_SLOW", "TP_DEFAULT", "STOP_LOSS", "STALL_EXIT",
            "EDGE_DECAY", "CATALYST_DECAY", "TIME_DECAY", "ROTATION", "LEGACY_CLEANUP",
        }
        position_pnl_percent = as_float(
            ticket.get("existing_position_unrealized_pnl_percent", ticket.get("position_pnl_percent", 0)),
            0,
        )
        remaining_edge = as_float(ticket.get("remaining_edge_percent", ticket.get("expected_edge_percent", 0)), 0)
        position_quality_score = as_float(ticket.get("position_quality_score", ticket.get("current_position_score", 100)), 100)
        replacement_score = as_float(ticket.get("replacement_candidate_score", ticket.get("new_candidate_score", 0)), 0)
        stalled_minutes = as_float(ticket.get("stalled_minutes", ticket.get("position_stalled_minutes", 0)), 0)
        catalyst_deteriorating = bool(ticket.get("catalyst_deteriorating", ticket.get("catalyst_weakening", False)))
        edge_deteriorating = bool(ticket.get("edge_deteriorating", False)) or remaining_edge < min_edge
        legacy_cleanup = bool(ticket.get("legacy_blocked_market", ticket.get("blocked_legacy_position", False)))
        cleanup_codes = {"STALL_EXIT", "EDGE_DECAY", "CATALYST_DECAY", "TIME_DECAY", "ROTATION", "LEGACY_CLEANUP"}
        cleanup_window_hours = env_float("MAX_CLEANUP_SELLS_WINDOW_HOURS", 0.5)
        max_cleanup_sells = env_int("MAX_CLEANUP_SELLS_PER_WATCHDOG_CYCLE", 2)
        cleanup_sells_recent = cleanup_sell_count_since(rows, cleanup_window_hours)

        if exit_reason not in allowed_exit_reasons:
            reasons.append("sell exits require explicit exit_reason: TP_FAST, TP_SLOW, TP_DEFAULT, STOP_LOSS, STALL_EXIT, EDGE_DECAY, CATALYST_DECAY, TIME_DECAY, ROTATION, or LEGACY_CLEANUP")
        elif exit_reason == "TP_FAST" and position_pnl_percent < env_float("FAST_MOVE_TAKE_PROFIT_LOW", env_float("FAST_PROFIT_EXIT_PERCENT", 8)):
            reasons.append("TP_FAST sell requires position PnL percent at/above fast take-profit threshold")
        elif exit_reason == "TP_SLOW" and position_pnl_percent < env_float("SLOW_MOVE_TAKE_PROFIT_LOW", 12):
            reasons.append("TP_SLOW sell requires position PnL percent at/above slow take-profit threshold")
        elif exit_reason == "TP_DEFAULT" and position_pnl_percent < env_float("TAKE_PROFIT_PERCENT_LOW", 10):
            reasons.append("TP_DEFAULT sell requires position PnL percent at/above default take-profit threshold")
        elif exit_reason == "STOP_LOSS" and position_pnl_percent > -env_float("STOP_LOSS_PERCENT_LOW", 12):
            reasons.append("STOP_LOSS sell requires position PnL percent at/below stop-loss threshold")
        elif exit_reason == "STALL_EXIT" and not (bool(ticket.get("position_stalled", False)) or stalled_minutes >= env_float("STALL_EXIT_MIN_MINUTES", 60)):
            reasons.append("STALL_EXIT sell requires position_stalled=true or stalled_minutes above threshold")
        elif exit_reason == "EDGE_DECAY" and not edge_deteriorating:
            reasons.append("EDGE_DECAY sell requires remaining edge below threshold or edge_deteriorating=true")
        elif exit_reason == "CATALYST_DECAY" and not catalyst_deteriorating:
            reasons.append("CATALYST_DECAY sell requires catalyst_deteriorating/catalyst_weakening=true")
        elif exit_reason == "TIME_DECAY" and not (0 <= hours_to_close <= env_float("TIME_DECAY_EXPIRY_HOURS", 6) and (edge_deteriorating or catalyst_deteriorating)):
            reasons.append("TIME_DECAY sell requires <TIME_DECAY_EXPIRY_HOURS and edge/catalyst deterioration")
        elif exit_reason == "ROTATION" and not (position_quality_score < env_float("POSITION_DECAY_WEAK_SCORE", 55) and replacement_score > env_float("OPPORTUNITY_COST_ROTATION_NEW_SCORE", 85)):
            reasons.append("ROTATION sell requires current position score <55 and replacement candidate score >85")
        elif exit_reason == "LEGACY_CLEANUP" and not legacy_cleanup:
            reasons.append("LEGACY_CLEANUP sell requires legacy_blocked_market=true or blocked_legacy_position=true")

        if exit_reason in cleanup_codes and cleanup_sells_recent >= max_cleanup_sells:
            reasons.append(f"cleanup sell throttle active: {cleanup_sells_recent} cleanup sells in last {cleanup_window_hours:.2f}h >= max {max_cleanup_sells}")

    if bool(ticket.get("would_average_down", False)) and not allow_scale_in:
        reasons.append("would average down and ALLOW_SCALE_IN=false")
    if action == "buy" and not allow_scale_in and (same_side_existing or unknown_side_existing):
        reasons.append("scale-in disabled by ALLOW_SCALE_IN=false")
    if action == "buy" and opposite_side_existing and not allow_partial_hedge:
        reasons.append("partial hedge disabled by ALLOW_PARTIAL_HEDGE=false")
    existing_event_exposure = as_float(ticket.get("existing_event_exposure_count", ticket.get("same_event_existing_position_count", 0)), 0)
    has_duplicate_event = bool(ticket.get("has_existing_same_event_exposure", False)) or existing_event_exposure != 0
    if action == "buy" and has_duplicate_event and not allow_same_event_reentry:
        reasons.append("duplicate same-event exposure disabled by ALLOW_SAME_EVENT_REENTRY=false")

    position_pnl = as_float(ticket.get("existing_position_unrealized_pnl_usd", 0), 0)
    if existing_position != 0 and position_pnl < 0 and action == "buy" and (same_side_existing or unknown_side_existing):
        reasons.append("existing losing exposure and ticket tries to average down")

    min_volume = env_float("MIN_VOLUME_USD", 5000)
    volume = as_float(ticket.get("volume_usd", ticket.get("volume_24h_usd", -1)))
    if action in {"sell", "cancel"}:
        pass
    elif volume < 0:
        reasons.append("volume_usd or volume_24h_usd missing; liquidity uncertain")
    elif volume < min_volume:
        reasons.append(f"volume {volume:.2f} below MIN_VOLUME_USD {min_volume:.2f}")

    opportunity_scoring_enabled = env_bool("OPPORTUNITY_SCORING_ENABLED", False)
    min_opportunity_score = env_float("MIN_OPPORTUNITY_SCORE", 70)
    score = None
    score_components: Dict[str, Any] = {}
    pre_move_allowed = False
    pre_move_label = ""
    pre_move_details: Dict[str, Any] = {}
    if opportunity_scoring_enabled and action == "buy":
        score, score_components, score_issues = opportunity_score(ticket, hours_to_close)
        if score_issues:
            reasons.extend(score_issues)
        if score < min_opportunity_score:
            reasons.append(f"opportunity score {score:.2f} below MIN_OPPORTUNITY_SCORE {min_opportunity_score:.2f}")
        pre_move_allowed, pre_move_label, pre_move_details, _pre_move_issues = pre_move_signal(ticket, score)
        reasons.extend(entry_timing_reasons(ticket, score))

        if env_bool("PROFIT_MODE_TIERED_SIZING_ENABLED", False):
            standard_max_order = env_float("PROFIT_MODE_STANDARD_MAX_ORDER_COST_USD", 3.0)
            mid_score_min = env_float("PROFIT_MODE_MID_SCORE_MIN", 70.0)
            high_score_min = env_float("PROFIT_MODE_HIGH_SCORE_MIN", 80.0)
            mid_score_max_order = env_float("PROFIT_MODE_MID_SCORE_MAX_ORDER_COST_USD", 2.0)
            elite_score_min = env_float("PROFIT_MODE_ELITE_SCORE_MIN", 85.0)
            elite_max_order = env_float("PROFIT_MODE_ELITE_MAX_ORDER_COST_USD", 5.0)
            elite_max_spread = env_float("PROFIT_MODE_ELITE_MAX_SPREAD_CENTS", 2.0)
            elite_external_required = env_bool("PROFIT_MODE_ELITE_EXTERNAL_SIGNAL_REQUIRED", True)
            external_favors = bool(ticket.get("external_signal_favors_outcome", ticket.get("underlying_signal_favors_outcome", False)))
            spread = parse_spread_cents(ticket)
            effective_tier_max = standard_max_order
            tier_label = "standard"
            if score < high_score_min:
                effective_tier_max = mid_score_max_order
                tier_label = "mid_score_small_size"
                if score < mid_score_min:
                    reasons.append(f"profit tier: score {score:.2f} below mid-score minimum {mid_score_min:.2f}")
            elite_qualified = score >= elite_score_min and spread >= 0 and spread <= elite_max_spread and (external_favors or not elite_external_required)
            if elite_qualified:
                effective_tier_max = elite_max_order
                tier_label = "elite"
            elif max_cost > standard_max_order:
                blockers = []
                if score < elite_score_min:
                    blockers.append(f"score {score:.2f} < {elite_score_min:.2f}")
                if spread < 0 or spread > elite_max_spread:
                    blockers.append(f"spread {spread:.2f}c > {elite_max_spread:.2f}c" if spread >= 0 else "spread missing")
                if elite_external_required and not external_favors:
                    blockers.append("external signal does not favor outcome")
                reasons.append("profit tier: orders above standard max require elite setup (" + "; ".join(blockers) + ")")
            if max_cost > effective_tier_max + 0.01:
                reasons.append(f"profit tier: max_cost_usd {max_cost:.2f} exceeds {tier_label} cap {effective_tier_max:.2f}")
            checks["profit_mode_tiered_sizing"] = {
                "enabled": True,
                "tier": tier_label,
                "effective_tier_max_order_cost_usd": effective_tier_max,
                "standard_max_order_cost_usd": standard_max_order,
                "mid_score_min": mid_score_min,
                "mid_score_max_order_cost_usd": mid_score_max_order,
                "high_score_min": high_score_min,
                "elite_score_min": elite_score_min,
                "elite_max_order_cost_usd": elite_max_order,
                "elite_max_spread_cents": elite_max_spread,
                "elite_external_signal_required": elite_external_required,
                "external_signal_favors_outcome": external_favors,
                "spread_cents": spread if spread >= 0 else None,
                "elite_qualified": elite_qualified,
            }

    checks.update(
        {
            "ticker": ticker,
            "category": category,
            "action": action,
            "side": side,
            "count": count,
            "limit_price_cents": price,
            "max_cost_usd": max_cost,
            "base_max_order_cost_usd": base_max_order,
            "effective_max_order_cost_usd": max_order,
            "strict_recovery_max_order_cost_usd": env_float("STRICT_RECOVERY_MAX_ORDER_COST_USD", 2),
            "strict_recovery_floor_active_for_order_size": strict_floor_active,
            "calculated_cost_usd": calculated_cost,
            "expected_edge_percent": edge,
            **edge_policy,
            "target_edge_low_percent": env_float("TARGET_EDGE_PERCENT_LOW", 3),
            "target_edge_high_percent": env_float("TARGET_EDGE_PERCENT_HIGH", 5),
            "prioritize_short_duration_hours": env_float("PRIORITIZE_SHORT_DURATION_HOURS", 24),
            "expand_acceptable_markets_after_idle": env_bool("EXPAND_ACCEPTABLE_MARKETS_AFTER_IDLE", False),
            "source_url_count": len(source_urls),
            "timestamp_et_parsed": timestamp.isoformat(timespec="seconds") if timestamp else None,
            "daily_live_trade_count": today_live_trade_count(rows),
            "anti_overtrading_enabled": env_bool("ANTI_OVERTRADING_ENABLED", False),
            "anti_overtrading_trades_in_window": trades_in_window,
            "anti_overtrading_max_trades_per_window": anti_overtrading_max,
            "anti_overtrading_window_hours": env_float("ANTI_OVERTRADING_WINDOW_HOURS", 2),
            "anti_overtrading_cooldown_hours": cooldown_hours,
            "anti_overtrading_cooldown_active": cooldown_active,
            "anti_overtrading_cooldown_until": cooldown_until,
            "max_concurrent_new_opportunity_trades": max_concurrent,
            "current_concurrent_new_opportunity_trades": current_concurrent,
            "local_open_exposure_usd": round(local_open_exposure(rows), 2),
            "current_daily_loss_usd": current_daily_loss,
            "session_realized_loss_usd": session_realized_loss,
            "opportunity_mode_session_reset_at": os.getenv("OPPORTUNITY_MODE_SESSION_RESET_AT", ""),
            "daily_loss_stop_enabled": daily_loss_stop_enabled,
            "active_loss_value_usd": active_loss_value,
            "active_loss_source": active_loss_source,
            "active_max_loss_usd": active_max_loss,
            "active_max_loss_source": active_max_loss_source,
            "current_open_exposure_env_usd": current_open_exposure_env,
            "current_open_exposure_effective_usd": round(current_open_exposure, 2),
            **exposure_cap_policy,
            "allow_scale_in": allow_scale_in,
            "allow_partial_hedge": allow_partial_hedge,
            "allow_same_event_reentry": allow_same_event_reentry,
            "existing_event_exposure_count": existing_event_exposure,
            "has_duplicate_same_event_exposure": has_duplicate_event,
            "existing_position_count": existing_position,
            "existing_position_side": existing_side,
            "exit_reason": str(ticket.get("exit_reason", ticket.get("exit_reason_code", ""))).strip().upper() if action == "sell" else "",
            "position_pnl_percent": as_float(ticket.get("existing_position_unrealized_pnl_percent", ticket.get("position_pnl_percent", 0)), 0) if action == "sell" else None,
            "remaining_edge_percent": as_float(ticket.get("remaining_edge_percent", ticket.get("expected_edge_percent", 0)), 0) if action == "sell" else None,
            "position_quality_score": as_float(ticket.get("position_quality_score", ticket.get("current_position_score", 100)), 100) if action == "sell" else None,
            "replacement_candidate_score": as_float(ticket.get("replacement_candidate_score", ticket.get("new_candidate_score", 0)), 0) if action == "sell" else None,
            "cleanup_sells_recent": cleanup_sell_count_since(rows, env_float("MAX_CLEANUP_SELLS_WINDOW_HOURS", 0.5)) if action == "sell" else None,
            "max_cleanup_sells_per_watchdog_cycle": env_int("MAX_CLEANUP_SELLS_PER_WATCHDOG_CYCLE", 2),
            "volume_usd": volume,
            "opportunity_scoring_enabled": opportunity_scoring_enabled,
            "min_opportunity_score": min_opportunity_score,
            "opportunity_score": score,
            "opportunity_score_components": score_components,
            "pre_move_detection_enabled": env_bool("PRE_MOVE_DETECTION_ENABLED", False),
            "pre_move_allowed": pre_move_allowed,
            "pre_move_label": pre_move_label,
            "pre_move_details": pre_move_details,
            "entry_timing_filter_enabled": env_bool("ENTRY_TIMING_FILTER_ENABLED", False),
            "entry_timing_large_move_percent": env_float("ENTRY_TIMING_LARGE_MOVE_PERCENT", 4.0),
            "high_score_reduced_entry_score": env_float("HIGH_SCORE_REDUCED_ENTRY_SCORE", 85),
            "high_score_late_entry_size_fraction": env_float("HIGH_SCORE_LATE_ENTRY_SIZE_FRACTION", 0.5),
            "late_entry_pullback_min_cents": env_float("LATE_ENTRY_PULLBACK_MIN_CENTS", 2),
            "late_entry_pullback_max_cents": env_float("LATE_ENTRY_PULLBACK_MAX_CENTS", 4),
            "profit_lock_max_concurrent_trades": env_int("PROFIT_LOCK_MAX_CONCURRENT_TRADES", 2),
            "valid": not reasons,
        }
    )
    return reasons, checks


def load_production_credentials() -> Tuple[str, Path]:
    key_id = os.getenv("KALSHI_PROD_API_KEY_ID", "").strip()
    key_path = os.getenv("KALSHI_PROD_PRIVATE_KEY_PATH", "").strip()
    if not key_id:
        raise RuntimeError("KALSHI_PROD_API_KEY_ID missing")
    if not key_path:
        raise RuntimeError("KALSHI_PROD_PRIVATE_KEY_PATH missing")
    path = Path(key_path)
    if not path.exists():
        raise RuntimeError("KALSHI_PROD_PRIVATE_KEY_PATH file not found")
    return key_id, path


def sign_headers(method: str, path_with_prefix: str, key_id: str, key_path: Path) -> Dict[str, str]:
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except Exception as e:  # pragma: no cover
        raise RuntimeError(f"missing cryptography dependency: {e}")

    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    ts_ms = str(int(datetime.now(tz=timezone.utc).timestamp() * 1000))
    clean_path = path_with_prefix.split("?", 1)[0]
    msg = f"{ts_ms}{method.upper()}{clean_path}".encode("utf-8")
    signature = private_key.sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": ts_ms,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def kalshi_request(method: str, endpoint: str, payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    if os.getenv("KALSHI_ENV", "demo").strip().lower() != "production":
        raise RuntimeError("live submit requires KALSHI_ENV=production")
    key_id, key_path = load_production_credentials()
    base_url = os.getenv("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2").rstrip("/")
    path_with_prefix = f"{API_PREFIX}{endpoint}"
    headers = sign_headers(method, path_with_prefix, key_id, key_path)
    try:
        import requests  # type: ignore
    except Exception as e:  # pragma: no cover
        raise RuntimeError(f"missing requests dependency: {e}")
    resp = requests.request(method.upper(), base_url + endpoint, headers=headers, json=payload, timeout=20)
    try:
        body = resp.json()
    except Exception:
        body = {"text": resp.text}
    if resp.status_code >= 400:
        raise RuntimeError(f"Kalshi API HTTP {resp.status_code}: {body}")
    return {"http_status": resp.status_code, "response": body}


def verify_market_exists(ticker: str) -> None:
    # Prevents fake/closed/nonexistent market tickets from reaching order submission.
    res = kalshi_request("GET", f"/markets/{ticker}")
    market = res.get("response", {}).get("market", {})
    status = str(market.get("status", "")).lower()
    if status and status not in {"open", "active"}:
        raise RuntimeError(f"market is not open: status={status}")


def submit_live_order(ticket: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    if env_bool("DRY_RUN", True):
        raise RuntimeError("DRY_RUN=true")
    if not env_bool("AUTO_TRADE_ENABLED", False):
        raise RuntimeError("AUTO_TRADE_ENABLED=false")
    if os.getenv("KALSHI_ENV", "demo").strip().lower() != "production":
        raise RuntimeError("KALSHI_ENV is not production")
    verify_market_exists(str(ticket["ticker"]).strip().upper())
    # Prefer the current Create Order path. Payload carries both current/V2-style
    # fields and legacy fields for compatibility; no market/batch order fields.
    return kalshi_request("POST", "/portfolio/orders", payload)


def cancel_live_order(ticket: Dict[str, Any]) -> Dict[str, Any]:
    if env_bool("DRY_RUN", True):
        raise RuntimeError("DRY_RUN=true")
    if not env_bool("AUTO_TRADE_ENABLED", False):
        raise RuntimeError("AUTO_TRADE_ENABLED=false")
    if os.getenv("KALSHI_ENV", "demo").strip().lower() != "production":
        raise RuntimeError("KALSHI_ENV is not production")
    order_id = str(ticket["order_id"]).strip()
    return kalshi_request("DELETE", f"/portfolio/orders/{order_id}")


def telegram_summary(
    status: str,
    ticket: Dict[str, Any],
    executor_result: str,
    rejection_reasons: List[str],
    client_order_id: str = "",
) -> str:
    reason = str(ticket.get("reason", ""))
    risk = str(ticket.get("risk", ticket.get("risk_note", "")) or "Not provided")
    rule_text = "PASS" if not rejection_reasons else "FAIL - " + "; ".join(rejection_reasons)
    volume = as_float(ticket.get("volume_usd", ticket.get("volume_24h_usd", 0)), 0)
    score_line = ""
    if env_bool("OPPORTUNITY_SCORING_ENABLED", False):
        hours_to_close = as_float(ticket.get("hours_to_close", ticket.get("duration_hours", -1)), -1)
        if hours_to_close < 0:
            close_time_raw = str(ticket.get("close_time", ticket.get("close_time_utc", ""))).strip()
            if close_time_raw:
                try:
                    close_dt = datetime.fromisoformat(close_time_raw.replace("Z", "+00:00"))
                    if close_dt.tzinfo is None:
                        close_dt = close_dt.replace(tzinfo=timezone.utc)
                    hours_to_close = (close_dt.astimezone(ET) - now_et()).total_seconds() / 3600.0
                except Exception:
                    hours_to_close = -1
        score, components, _ = opportunity_score(ticket, hours_to_close)
        score_line = f"Opportunity score: {score:.2f}/100 ({components})"
    lines = [
            status,
            f"Mode: {mode_label()}",
            f"Ticker: {str(ticket.get('ticker', '')).upper()}",
            f"Category: {str(ticket.get('category', '')).lower()}",
            f"Side: {str(ticket.get('side', '')).upper()}",
            f"Action: {str(ticket.get('action', '')).upper()}",
            f"Limit price: {ticket.get('limit_price_cents', '')}c",
            f"Contracts: {ticket.get('count', '')}",
            f"Max cost: ${as_float(ticket.get('max_cost_usd'), 0):.2f}",
            f"Expected edge: {as_float(ticket.get('expected_edge_percent'), 0):.2f}%",
            f"Volume: ${volume:,.2f}",
        ]
    if score_line:
        lines.append(score_line)
    lines.extend(
        [
            f"Reason: {reason}",
            f"Risk: {risk}",
            f"Rule check: {rule_text}",
            f"Executor result: {executor_result}",
            f"Client order ID: {client_order_id or 'N/A'}",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    load_dotenv(ENV_PATH)
    ensure_csv(TRADES_CSV, TRADE_HEADERS)
    ensure_csv(REJECTED_CSV, REJECTED_HEADERS)

    parser = argparse.ArgumentParser(description="Kalshi guarded autopilot executor")
    parser.add_argument("json", nargs="?", help="JSON trade ticket string. If omitted, stdin is read.")
    parser.add_argument("--ticket", help="Path to JSON trade ticket file")
    args = parser.parse_args()

    run_id = str(uuid.uuid4())
    logged_at = iso_et()
    ticket = read_json_ticket(args)
    rows = read_trade_rows()
    rejection_reasons, rule_checks = validate_ticket(ticket, rows)

    dry_run = env_bool("DRY_RUN", True)
    auto_enabled = env_bool("AUTO_TRADE_ENABLED", False)
    env_name = os.getenv("KALSHI_ENV", "demo").strip().lower()
    client_order_id = ""
    final_payload: Dict[str, Any] = {}

    if rejection_reasons:
        status = "REJECTED"
        executor_result = "NO_ORDER: rule validation failed"
    elif dry_run:
        status = "SKIPPED"
        client_order_id = "dryrun-" + str(uuid.uuid4())
        final_payload = normalize_order_payload(ticket, client_order_id)
        print("Final order payload:")
        print(json.dumps(final_payload, indent=2, sort_keys=True))
        executor_result = "NO_ORDER: DRY_RUN=true"
    elif not auto_enabled:
        status = "SKIPPED"
        executor_result = "NO_ORDER: AUTO_TRADE_ENABLED=false"
    elif env_name != "production":
        status = "SKIPPED"
        executor_result = "NO_ORDER: KALSHI_ENV is not production"
    else:
        action = str(ticket.get("action", "")).strip().lower()
        try:
            if action == "cancel":
                final_payload = {"order_id": str(ticket.get("order_id", "")).strip()}
                print("Final cancel payload:")
                print(json.dumps(final_payload, indent=2, sort_keys=True))
                result = cancel_live_order(ticket)
                status = "PLACED"
                executor_result = "LIVE_CANCELED: " + json.dumps(result, separators=(",", ":"))
            else:
                client_order_id = "kalshi-autopilot-" + str(uuid.uuid4())
                final_payload = normalize_order_payload(ticket, client_order_id)
                print("Final order payload:")
                print(json.dumps(final_payload, indent=2, sort_keys=True))
                result = submit_live_order(ticket, final_payload)
                status = "PLACED"
                executor_result = "LIVE_PLACED: " + json.dumps(result, separators=(",", ":"))
        except Exception as e:
            status = "REJECTED"
            rejection_reasons = [f"executor submission failed: {e}"]
            executor_result = "NO_ORDER: " + str(e)

    raw_ticket = json.dumps(ticket, ensure_ascii=False, separators=(",", ":"))
    rule_json = json.dumps(rule_checks, ensure_ascii=False, separators=(",", ":"))
    source_urls = json.dumps(normalize_urls(ticket.get("source_urls")), ensure_ascii=False)
    payload_json = json.dumps(final_payload, ensure_ascii=False, separators=(",", ":")) if final_payload else ""
    volume = as_float(ticket.get("volume_usd", ticket.get("volume_24h_usd", 0)), 0)

    common = {
        "run_id": run_id,
        "logged_at_et": logged_at,
        "status": status,
        "mode": mode_label(),
        "executor_result": executor_result,
        "client_order_id": client_order_id,
        "ticker": str(ticket.get("ticker", "")).upper(),
        "category": str(ticket.get("category", "")).lower(),
        "action": str(ticket.get("action", "")).lower(),
        "side": str(ticket.get("side", "")).lower(),
        "count": ticket.get("count", ""),
        "limit_price_cents": ticket.get("limit_price_cents", ""),
        "max_cost_usd": ticket.get("max_cost_usd", ""),
        "expected_edge_percent": ticket.get("expected_edge_percent", ""),
        "volume_usd": volume,
        "reason": ticket.get("reason", ""),
        "risk": ticket.get("risk", ticket.get("risk_note", "")),
        "source_urls": source_urls,
        "timestamp_et": ticket.get("timestamp_et", ""),
        "final_order_payload_json": payload_json,
        "rule_check_json": rule_json,
        "raw_ticket_json": raw_ticket,
    }
    append_csv(TRADES_CSV, TRADE_HEADERS, common)
    if status == "REJECTED":
        rejected = dict(common)
        rejected["rejection_reasons"] = "; ".join(rejection_reasons)
        append_csv(REJECTED_CSV, REJECTED_HEADERS, rejected)

    print(telegram_summary(status, ticket, executor_result, rejection_reasons, client_order_id))
    return 0 if status != "REJECTED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
