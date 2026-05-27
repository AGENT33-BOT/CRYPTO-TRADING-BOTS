#!/usr/bin/env python3
"""Kalshi performance report — fetches live balance, today's PnL, open positions, and recent trades.
Outputs JSON for Telegram delivery."""
import json, os, base64, sys
from pathlib import Path
from datetime import datetime, timezone
import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

ENV_PATH = Path(r"C:\Users\digim\kalshi-autopilot\.env")

def load_env():
    for raw in ENV_PATH.read_text("utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ[k.strip()] = v.strip().strip('"').strip("'")

def sign(key_id, private_key, method, path):
    ts = str(int(datetime.now(timezone.utc).timestamp() * 1000))
    clean = path.split("?", 1)[0]
    sig = private_key.sign(
        f"{ts}{method.upper()}{clean}".encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

def main():
    load_env()
    
    # Debug
    has_key = "KALSHI_PROD_API_KEY_ID" in os.environ
    has_path = "KALSHI_PROD_PRIVATE_KEY_PATH" in os.environ
    if not has_key or not has_path:
        print(json.dumps({"error": f"env missing: key={has_key}, path={has_path}"}))
        return

    key_id = os.environ["KALSHI_PROD_API_KEY_ID"]
    key_path_str = os.environ.get("KALSHI_PROD_PRIVATE_KEY_PATH", os.environ.get("KALSHI_PRIVATE_KEY_PATH", ""))
    key_path = Path(key_path_str)
    
    if not key_path.exists():
        print(json.dumps({"error": f"key file not found: {key_path}"}))
        return
    
    base = os.environ.get("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2")
    private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)

    def api_get(path):
        clean_path = path
        if not clean_path.startswith("/trade-api"):
            clean_path = f"/trade-api/v2{clean_path}"
        headers = sign(key_id, private_key, "GET", clean_path)
        return requests.get(f"{base}{path}", headers=headers, timeout=20).json()

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # 1. Balance
    bal = api_get("/portfolio/balance")
    cash = float(bal.get("balance_dollars", 0))
    portfolio_val = int(bal.get("portfolio_value", 0)) / 100

    # 2. Today's PnL from fills
    fills_data = api_get("/portfolio/fills?limit=500")
    fills = fills_data.get("fills", [])
    today_pnl = 0
    today_fill_count = 0
    for f in fills:
        ft = f.get("created_time", "")
        if ft.startswith(today):
            realized = float(f.get("realized_pnl_cents", f.get("realized_pnl", 0)))
            if realized != 0:
                today_pnl += realized
                today_fill_count += 1

    today_pnl_usd = today_pnl / 100

    # 3. Open crypto positions
    pos_data = api_get("/portfolio/positions?limit=100")
    crypto_positions = []
    for p in pos_data.get("market_positions", []):
        tick = p.get("ticker", "")
        fp = float(p.get("position_fp", 0))
        exposure = float(p.get("market_exposure_dollars", 0))
        if any(tick.startswith(prefix) for prefix in ["KXBTCD", "KXETHD", "KXSOLD", "KXXRPD"]):
            if abs(fp) > 0:
                crypto_positions.append({
                    "ticker": tick,
                    "side": "YES" if fp > 0 else "NO",
                    "count": abs(fp),
                    "exposure": round(exposure, 2),
                })

    total_exposure = round(sum(p["exposure"] for p in crypto_positions), 2)
    pos_count = len(crypto_positions)

    # 4. Today's trades
    recent_trades = []
    for f in fills:
        ft = f.get("created_time", "")
        if not ft.startswith(today):
            continue
        recent_trades.append({
            "time": ft[11:16],
            "ticker": f["ticker"],
            "action": f["action"],
            "side": f.get("side", ""),
            "count": float(f.get("count_fp", 0)),
            "price": f"{float(f.get('no_price_dollars', 0))*100:.0f}c",
        })
    recent_trades = recent_trades[-8:]  # last 8

    # 5. Daily loss
    daily_loss = round(abs(min(today_pnl, 0)) / 100, 2)
    max_loss = float(os.environ.get("MAX_DAILY_LOSS_USD", "10"))

    output = {
        "timestamp_et": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "balance": cash,
        "portfolio_val": portfolio_val,
        "total_value": round(cash + portfolio_val, 2),
        "today_pnl_usd": today_pnl_usd,
        "today_fills": today_fill_count,
        "open_positions": pos_count,
        "open_exposure": total_exposure,
        "daily_loss": daily_loss,
        "max_daily_loss": max_loss,
        "loss_remaining": round(max_loss - daily_loss, 2),
        "live_mode": True,
        "positions": crypto_positions,
        "recent_trades": recent_trades,
    }

    print(json.dumps(output))

if __name__ == "__main__":
    main()
