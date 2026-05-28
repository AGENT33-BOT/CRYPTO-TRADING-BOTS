#!/usr/bin/env python3
"""Kalshi autopilot self-learning layer.

Reads the latest local Kalshi state snapshots written by the cron workers
(portfolio.json, fills.json, orders_executed.json) and writes learning_state.json.
This script never places orders and never reads/prints secrets.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None

APP_DIR = Path(__file__).resolve().parent
STATE_PATH = APP_DIR / "learning_state.json"
ET = ZoneInfo("America/New_York") if ZoneInfo else timezone(timedelta(hours=-5))


def load_json(name: str) -> Dict[str, Any]:
    path = APP_DIR / name
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception as exc:
        return {"_error": f"failed to parse {name}: {exc}"}


def parse_dt(value: str) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ET)
    except Exception:
        return None


def category_for(ticker: str) -> str:
    t = (ticker or "").upper()
    if t.startswith("KXBTC") or "BTCD" in t or "BTC" in t:
        return "crypto_btc"
    if t.startswith("KXHIGH") or "TEMP" in t or "RAIN" in t or "SNOW" in t or "WX" in t:
        return "weather"
    if t.startswith("KXSB") or "GAME" in t or "NBA" in t or "MLB" in t or "NFL" in t or "UCL" in t or "EPL" in t:
        return "sports"
    if "FED" in t or "CPI" in t or "UNEMP" in t or "GDP" in t:
        return "economics"
    if "PRES" in t or "NEWS" in t or "SCOTUS" in t:
        return "politics_news"
    return "other"


def money(value: Any) -> float:
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def main() -> None:
    now = datetime.now(ET)
    portfolio = load_json("portfolio.json")
    fills = load_json("fills.json")
    positions = portfolio.get("positions") or []
    fills_list = fills.get("fills") or []

    windows = {
        "today": now.date(),
        "last_3d_start": now - timedelta(days=3),
        "last_7d_start": now - timedelta(days=7),
    }

    cat = defaultdict(lambda: {
        "realized_today": 0.0,
        "fees_today": 0.0,
        "closed_today": 0,
        "wins_today": 0,
        "losses_today": 0,
        "realized_3d": 0.0,
        "closed_3d": 0,
        "wins_3d": 0,
        "losses_3d": 0,
        "examples": [],
    })

    open_exposure_by_cat = defaultdict(float)
    open_positions = []

    for p in positions:
        ticker = p.get("ticker", "")
        c = category_for(ticker)
        updated = parse_dt(p.get("last_updated_ts", ""))
        realized = money(p.get("realized_pnl_dollars"))
        fees = money(p.get("fees_paid_dollars"))
        pos = money(p.get("position_fp"))
        exposure = money(p.get("market_exposure_dollars"))
        if abs(pos) > 1e-9 or exposure > 1e-9:
            open_exposure_by_cat[c] += exposure
            open_positions.append({
                "ticker": ticker,
                "category": c,
                "position": pos,
                "exposure": round(exposure, 2),
                "updated_et": updated.isoformat() if updated else None,
            })
        if not updated:
            continue
        if updated.date() == windows["today"]:
            row = cat[c]
            row["realized_today"] += realized
            row["fees_today"] += fees
            row["closed_today"] += 1
            if realized > 0:
                row["wins_today"] += 1
            elif realized < 0:
                row["losses_today"] += 1
            row["examples"].append({"ticker": ticker, "pnl": round(realized, 2), "fees": round(fees, 2)})
        if updated >= windows["last_3d_start"]:
            row = cat[c]
            row["realized_3d"] += realized
            row["closed_3d"] += 1
            if realized > 0:
                row["wins_3d"] += 1
            elif realized < 0:
                row["losses_3d"] += 1

    fill_cat = defaultdict(lambda: {"fills_today": 0, "fees_today": 0.0, "buy_cost_today": 0.0, "sell_proceeds_today": 0.0})
    for f in fills_list:
        dt = parse_dt(f.get("created_time", ""))
        if not dt or dt.date() != windows["today"]:
            continue
        ticker = f.get("ticker") or f.get("market_ticker") or ""
        c = category_for(ticker)
        side = f.get("side") or f.get("outcome_side")
        price = money(f.get(f"{side}_price_dollars")) if side in ("yes", "no") else 0.0
        amt = money(f.get("count_fp")) * price
        fill_cat[c]["fills_today"] += 1
        fill_cat[c]["fees_today"] += money(f.get("fee_cost"))
        if f.get("action") == "buy":
            fill_cat[c]["buy_cost_today"] += amt
        elif f.get("action") == "sell":
            fill_cat[c]["sell_proceeds_today"] += amt

    categories: Dict[str, Any] = {}
    adjustments: Dict[str, Any] = {}
    for c, row in cat.items():
        frow = fill_cat.get(c, {})
        today_winrate = row["wins_today"] / max(1, row["wins_today"] + row["losses_today"])
        winrate_3d = row["wins_3d"] / max(1, row["wins_3d"] + row["losses_3d"])
        categories[c] = {
            **{k: round(v, 2) if isinstance(v, float) else v for k, v in row.items() if k != "examples"},
            "today_winrate": round(today_winrate, 2),
            "winrate_3d": round(winrate_3d, 2),
            "open_exposure": round(open_exposure_by_cat[c], 2),
            "fills_today": frow.get("fills_today", 0),
            "buy_cost_today": round(frow.get("buy_cost_today", 0.0), 2),
            "sell_proceeds_today": round(frow.get("sell_proceeds_today", 0.0), 2),
            "examples": sorted(row["examples"], key=lambda x: x["pnl"])[:5],
        }

        adj = {
            "priority_delta": 0,
            "score_min_bump": 0,
            "max_order_cap_usd": None,
            "require_extra_confirmation_signal": False,
            "pause_new_entries_hours": 0,
            "reason": [],
        }
        # Hard lessons from recent results: bad category performance should reduce size/frequency,
        # not disable the category forever.
        if row["realized_today"] <= -3.0 or (row["losses_today"] >= 2 and today_winrate < 0.4):
            adj["priority_delta"] -= 25
            adj["score_min_bump"] += 7
            adj["max_order_cap_usd"] = 5
            adj["require_extra_confirmation_signal"] = True
            adj["reason"].append("today drawdown or low winrate")
        if row["realized_today"] <= -5.0:
            adj["priority_delta"] -= 20
            adj["score_min_bump"] += 3
            adj["max_order_cap_usd"] = 3
            adj["pause_new_entries_hours"] = 6
            adj["reason"].append("large same-day category loss: cool down")
        if row["closed_3d"] >= 4 and row["realized_3d"] < -5.0 and winrate_3d < 0.45:
            adj["priority_delta"] -= 20
            adj["score_min_bump"] += 5
            adj["max_order_cap_usd"] = min(adj["max_order_cap_usd"] or 10, 5)
            adj["require_extra_confirmation_signal"] = True
            adj["reason"].append("3-day negative category trend")
        if row["closed_today"] >= 2 and row["realized_today"] > 2.0 and today_winrate >= 0.6:
            adj["priority_delta"] += 10
            adj["reason"].append("positive same-day performance")
        if adj["reason"]:
            adjustments[c] = adj

    # Specific playbook hint: recent temperature/weather losses should make weather stricter.
    if categories.get("weather", {}).get("realized_today", 0) <= -3.0:
        adjustments.setdefault("weather", {
            "priority_delta": -25,
            "score_min_bump": 7,
            "max_order_cap_usd": 5,
            "require_extra_confirmation_signal": True,
            "pause_new_entries_hours": 0,
            "reason": [],
        })
        if "temperature/weather loss cluster" not in adjustments["weather"]["reason"]:
            adjustments["weather"]["reason"].append("temperature/weather loss cluster")

    state = {
        "generated_at_et": now.isoformat(),
        "mode": "advisory_learning_no_orders",
        "instructions_for_scanner": [
            "Apply category adjustments before ranking candidates.",
            "Never disable an allowed category permanently; use temporary priority/score/size adjustments only.",
            "If max_order_cap_usd is lower than .env elite cap, obey the lower learned cap for that category.",
            "If require_extra_confirmation_signal is true, require fresh independent external/underlying signal plus tight spread before submitting a ticket.",
            "If pause_new_entries_hours > 0, do not open new buy entries in that category during the pause unless user explicitly overrides.",
            "Keep politics/news report-only regardless of learning output.",
        ],
        "category_stats": categories,
        "category_adjustments": adjustments,
        "open_positions": open_positions,
    }
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True))
    print(json.dumps({
        "learning_state_path": str(STATE_PATH),
        "generated_at_et": state["generated_at_et"],
        "category_adjustments": adjustments,
        "summary": {c: {"pnl_today": v.get("realized_today"), "fills_today": v.get("fills_today"), "open_exposure": v.get("open_exposure")} for c, v in categories.items()},
    }, indent=2))


if __name__ == "__main__":
    main()
