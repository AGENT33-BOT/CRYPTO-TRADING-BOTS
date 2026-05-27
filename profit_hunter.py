#!/usr/bin/env python3
"""
Profit hunter for live/next-day Kalshi opportunities.

Goal: find fewer-but-better edge candidates by using outside signals, not just
volume/spread scoring.

Currently models:
- BTC daily strikes: Coinbase/Kraken spot + volatility model, near-term only.
- Weather high-temp bins: live NWS observations + NWS hourly forecast for known stations.

Writes profit_hunter.json and prints a concise top-candidate report.
Never places orders directly.
"""
import os, json, time, base64, math, re
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import urlencode

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

APP = Path(__file__).resolve().parent
ET = ZoneInfo("America/New_York") if ZoneInfo else timezone(timedelta(hours=-5))

for raw in (APP / ".env").read_text(encoding="utf-8").splitlines():
    s = raw.strip()
    if s and not s.startswith("#") and "=" in s:
        k, v = s.split("=", 1)
        os.environ[k.strip()] = v.strip().strip('"').strip("'")

BASE = os.environ.get("KALSHI_BASE_URL", "https://external-api.kalshi.com/trade-api/v2").rstrip("/")
KEY = os.environ["KALSHI_PROD_API_KEY_ID"]
KEY_PATH = Path(os.environ["KALSHI_PROD_PRIVATE_KEY_PATH"])
PRIV = serialization.load_pem_private_key(KEY_PATH.read_bytes(), password=None)


def hdr(method, endpoint):
    ts = str(int(time.time() * 1000))
    path = "/trade-api/v2" + endpoint.split("?", 1)[0]
    sig = PRIV.sign(
        f"{ts}{method.upper()}{path}".encode(),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": KEY,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def get(endpoint, params=None):
    r = requests.get(BASE + endpoint + (("?" + urlencode(params)) if params else ""), headers=hdr("GET", endpoint), timeout=25)
    try:
        body = r.json()
    except Exception:
        body = {"text": r.text}
    if r.status_code >= 400:
        raise RuntimeError(f"{endpoint} {r.status_code} {body}")
    return body


def cents(v):
    if v is None:
        return None
    try:
        f = float(v)
        return int(round(f * 100)) if f <= 1 else int(round(f))
    except Exception:
        return None


def fl(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def fetch_json(url, timeout=12):
    return requests.get(url, timeout=timeout, headers={"User-Agent": "hermes-kalshi-profit-hunter/1.0"}).json()


def normal_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def parse_temp_bin(ticker, title=""):
    # Examples: KXHIGHNY-26MAY19-B93.5 => 93-94F-ish, KXHIGHLAX-26MAY20-T76 => below 76F / threshold
    m = re.search(r"-(B|T)(\d+(?:\.\d+)?)", ticker)
    if not m:
        return None
    typ, raw = m.group(1), float(m.group(2))
    if typ == "B":
        # Kalshi B93.5 usually means 93-94 degrees; midpoint label ends .5
        lo = math.ceil(raw - 0.5)
        hi = math.floor(raw + 0.5)
        return {"type": "bin", "lo": lo, "hi": hi, "raw": raw}
    return {"type": "threshold_below", "threshold": raw, "raw": raw}


WEATHER_POINTS = {
    # ticker prefix: station, NWS grid endpoint
    "KXHIGHNY": {"station": "KNYC", "grid_hourly": "https://api.weather.gov/gridpoints/OKX/34,45/forecast/hourly", "name": "NYC Central Park"},
    "KXLOWNY": {"station": "KNYC", "grid_hourly": "https://api.weather.gov/gridpoints/OKX/34,45/forecast/hourly", "name": "NYC Central Park"},
    "KXHIGHLAX": {"station": "KLAX", "grid_hourly": "https://api.weather.gov/gridpoints/LOX/154,44/forecast/hourly", "name": "Los Angeles Airport"},
    "KXLOWLAX": {"station": "KLAX", "grid_hourly": "https://api.weather.gov/gridpoints/LOX/154,44/forecast/hourly", "name": "Los Angeles Airport"},
    "KXHIGHCHI": {"station": "KMDW", "grid_hourly": "https://api.weather.gov/gridpoints/LOT/73,73/forecast/hourly", "name": "Chicago Midway"},
    "KXLOWCHI": {"station": "KMDW", "grid_hourly": "https://api.weather.gov/gridpoints/LOT/73,73/forecast/hourly", "name": "Chicago Midway"},
    "KXHIGHMIA": {"station": "KMIA", "grid_hourly": "https://api.weather.gov/gridpoints/MFL/109,50/forecast/hourly", "name": "Miami"},
    "KXLOWMIA": {"station": "KMIA", "grid_hourly": "https://api.weather.gov/gridpoints/MFL/109,50/forecast/hourly", "name": "Miami"},
}


def weather_signal(market):
    ticker = market["ticker"]
    prefix = next((p for p in WEATHER_POINTS if ticker.startswith(p)), None)
    if not prefix:
        return None
    info = WEATHER_POINTS[prefix]
    parsed = parse_temp_bin(ticker, market.get("title") or "")
    if not parsed:
        return None

    # Pull observations and hourly forecast.
    obs_url = f"https://api.weather.gov/stations/{info['station']}/observations?limit=80"
    try:
        obs = fetch_json(obs_url).get("features", [])
    except Exception as e:
        obs = []
    temps_f = []
    for o in obs:
        c = (((o.get("properties") or {}).get("temperature") or {}).get("value"))
        if c is not None:
            temps_f.append(c * 9 / 5 + 32)
    observed_high = max(temps_f) if temps_f else None

    try:
        hourly = fetch_json(info["grid_hourly"]).get("properties", {}).get("periods", [])
    except Exception:
        hourly = []
    now_et = datetime.now(tz=ET)
    # Use remaining today local-time hourly forecast.
    forecast_temps = []
    for p in hourly[:36]:
        try:
            st = datetime.fromisoformat(p["startTime"])
            if st.tzinfo is None:
                st = st.replace(tzinfo=ET)
            st_et = st.astimezone(ET)
            if st_et.date() == now_et.date() and st_et >= now_et - timedelta(hours=1):
                forecast_temps.append(float(p.get("temperature")))
        except Exception:
            pass
    forecast_high = max(forecast_temps) if forecast_temps else None
    projected_high = max(x for x in [observed_high, forecast_high] if x is not None) if (observed_high is not None or forecast_high is not None) else None
    if projected_high is None:
        return None

    # Model probability with a normal error around projection. Smaller sigma near close.
    close = market.get("close_time") or market.get("expiration_time")
    hrs = None
    if close:
        try:
            hrs = (datetime.fromisoformat(close.replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 3600
        except Exception:
            pass
    sigma = 1.35 if hrs is not None and hrs < 6 else 1.9
    if parsed["type"] == "bin":
        # continuity-corrected probability high in [lo, hi]
        p_yes = normal_cdf((parsed["hi"] + 0.5 - projected_high) / sigma) - normal_cdf((parsed["lo"] - 0.5 - projected_high) / sigma)
        label = f"projected {projected_high:.1f}F vs bin {parsed['lo']}-{parsed['hi']}F"
    else:
        th = parsed["threshold"]
        # T76 = below 76-ish; assume resolves YES if high < threshold
        p_yes = normal_cdf((th - projected_high) / sigma)
        label = f"projected {projected_high:.1f}F vs below {th:.0f}F"

    return {
        "model_yes_pct": max(0, min(100, p_yes * 100)),
        "observed_high_f": None if observed_high is None else round(observed_high, 1),
        "forecast_high_f": None if forecast_high is None else round(forecast_high, 1),
        "projected_high_f": round(projected_high, 1),
        "note": f"{info['name']}: {label}; obs_high={observed_high and round(observed_high,1)}, fcst_high={forecast_high and round(forecast_high,1)}",
        "source_urls": [obs_url, info["grid_hourly"]],
    }


def btc_spot():
    out = {}
    try:
        out["coinbase"] = float(fetch_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")["data"]["amount"])
    except Exception as e:
        out["coinbase_error"] = str(e)
    try:
        j = fetch_json("https://api.kraken.com/0/public/Ticker?pair=XBTUSD")
        out["kraken"] = float(j["result"][next(iter(j["result"]))]["c"][0])
    except Exception as e:
        out["kraken_error"] = str(e)
    vals = [v for v in [out.get("coinbase"), out.get("kraken")] if isinstance(v, (float, int))]
    out["spot"] = sum(vals) / len(vals) if vals else None
    return out


def score_edge_candidate(r):
    # Edge-first scoring: edge and external model dominate; liquidity/spread still matter.
    edge = r.get("edge_pct", 0.0)
    spread = r.get("spread", 99)
    vol = r.get("volume_24h", 0.0)
    hrs = r.get("hours_to_close") or 24
    score = 0.0
    score += max(0, min(45, edge * 6))              # 7.5pp edge caps this bucket
    score += 18 if spread <= 1 else 12 if spread <= 2 else 6 if spread <= 4 else -10
    score += min(17, 5 + 12 * min(1, max(0, vol - 1500) / 10000))
    score += max(0, min(15, (24 - hrs) / 24 * 15))
    score += 5 if r.get("external_signal_favors_outcome") else 0
    return round(score, 1)


def main():
    now = datetime.now(timezone.utc)
    bal = get("/portfolio/balance")
    pos = get("/portfolio/positions", {"limit": 1000}).get("market_positions", [])
    active = [p for p in pos if abs(fl(p.get("position_fp"))) > 1e-9]
    active_tickers = {p.get("ticker") for p in active}
    active_prefixes = {"-".join((p.get("ticker") or "").split("-")[:2]) for p in active}

    # Deep event scan.
    events = []
    cursor = None
    for _ in range(35):
        params = {"limit": 200, "with_nested_markets": "true", "status": "open"}
        if cursor:
            params["cursor"] = cursor
        d = get("/events", params)
        events.extend(d.get("events", []))
        cursor = d.get("cursor")
        if not cursor:
            break

    btc = btc_spot()
    raw_markets = []
    for ev in events:
        for m in ev.get("markets", []) or []:
            t = m.get("ticker") or ""
            close = m.get("close_time") or m.get("expiration_time")
            try:
                hrs = (datetime.fromisoformat(close.replace("Z", "+00:00")) - now).total_seconds() / 3600 if close else None
            except Exception:
                hrs = None
            if hrs is None or not (0 < hrs <= 30):
                continue
            yb, ya = cents(m.get("yes_bid_dollars") or m.get("yes_bid")), cents(m.get("yes_ask_dollars") or m.get("yes_ask"))
            nb, na = cents(m.get("no_bid_dollars") or m.get("no_bid")), cents(m.get("no_ask_dollars") or m.get("no_ask"))
            vol = fl(m.get("volume_24h_fp") or m.get("volume_24h") or m.get("volume_fp") or m.get("volume"))
            if vol < 1000:
                continue
            raw_markets.append({
                "event_ticker": ev.get("event_ticker"), "series_ticker": ev.get("series_ticker"),
                "ticker": t, "title": m.get("title"), "subtitle": m.get("subtitle"),
                "rules_primary": (m.get("rules_primary") or "")[:500],
                "yes_bid": yb, "yes_ask": ya, "no_bid": nb, "no_ask": na,
                "volume_24h": vol, "open_interest": m.get("open_interest_fp") or m.get("open_interest"),
                "close_time": close, "hours_to_close": hrs,
                "has_existing_same_event_exposure": t in active_tickers or "-".join(t.split("-")[:2]) in active_prefixes,
            })

    candidates = []
    spot = btc.get("spot")
    for r in raw_markets:
        t = r["ticker"]
        category = None
        model_yes = None
        model_note = ""
        sources = []

        if t.startswith("KXBTCD-") and spot:
            mt = re.search(r"-T(\d+(?:\.\d+)?)", t)
            if not mt:
                continue
            strike = float(mt.group(1))
            hrs = max(0.1, r["hours_to_close"] or 1)
            # Use slightly fatter intraday sigma to avoid false confidence.
            sigma = 0.020 * math.sqrt(hrs / 24) * spot
            z = (spot - strike) / sigma
            model_yes = normal_cdf(z) * 100
            category = "crypto"
            model_note = f"BTC spot ${spot:,.0f}; strike ${strike:,.0f}; sigma ${sigma:,.0f}"
            sources = ["https://api.coinbase.com/v2/prices/BTC-USD/spot", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"]
        elif any(t.startswith(p) for p in WEATHER_POINTS):
            ws = weather_signal(r)
            if not ws:
                continue
            model_yes = ws["model_yes_pct"]
            category = "weather"
            model_note = ws["note"]
            sources = ws["source_urls"]
        else:
            continue

        for side, ask, bid in [("yes", r["yes_ask"], r["yes_bid"]), ("no", r["no_ask"], r["no_bid"] )]:
            if ask is None or bid is None or ask < 12 or ask > 88:
                continue
            spread = ask - bid
            if spread > 5:
                continue
            model_prob = model_yes if side == "yes" else (100 - model_yes)
            edge = model_prob - ask
            # Require real edge; this is the profitability filter.
            if edge < 1.5:
                continue
            external_favors = edge >= 2.5
            c = {
                **r,
                "category": category,
                "side": side,
                "ask": ask,
                "bid": bid,
                "spread": spread,
                "model_prob_pct": round(model_prob, 1),
                "expected_edge_percent": round(edge, 1),
                "edge_pct": round(edge, 1),
                "external_signal_favors_outcome": external_favors,
                "model_note": model_note,
                "source_urls": sources + ["https://kalshi.com/markets/" + t],
            }
            c["profit_score"] = score_edge_candidate(c)
            candidates.append(c)

    candidates.sort(key=lambda x: (x["profit_score"], x["expected_edge_percent"], x["volume_24h"]), reverse=True)
    report = {
        "timestamp_et": datetime.now(tz=ET).isoformat(timespec="seconds"),
        "account": {
            "cash_usd": fl(bal.get("balance")) / 100,
            "portfolio_market_value_usd": fl(bal.get("portfolio_value")) / 100,
            "portfolio_value_usd": (fl(bal.get("balance")) + fl(bal.get("portfolio_value"))) / 100,
            "active_positions": len(active),
            "open_exposure_usd": sum(fl(p.get("market_exposure_dollars")) for p in active),
        },
        "btc": btc,
        "markets_considered": len(raw_markets),
        "edge_candidates": len(candidates),
        "top_candidates": candidates[:30],
    }
    (APP / "profit_hunter.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
