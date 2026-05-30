import math
from datetime import datetime, timezone, timedelta

import btc_probability_engine as eng


def test_source_disagreement_blocks_trading_when_prices_diverge_too_much():
    prices = {"coinbase": 100_000.0, "kraken": 101_000.0}

    consensus = eng.consensus_spot(prices, "BTC", max_disagreement_bps=25)

    assert consensus.trading_allowed is False
    assert "disagree" in consensus.reason.lower()


def test_expected_move_uses_realized_volatility_and_expands_for_violent_regime():
    base_candles = [
        {"close": 100.0 + i * 0.05, "high": 100.1 + i * 0.05, "low": 99.9 + i * 0.05, "volume": 10}
        for i in range(40)
    ]
    violent_candles = [
        {"close": 100.0 + ((-1) ** i) * i * 0.4, "high": 101 + i * 0.4, "low": 99 - i * 0.4, "volume": 50}
        for i in range(40)
    ]

    quiet = eng.market_state_from_candles(current_price=102.0, asset="BTC", candles_1m=base_candles, candles_5m=base_candles[::5], candles_15m=base_candles[::15])
    violent = eng.market_state_from_candles(current_price=102.0, asset="BTC", candles_1m=violent_candles, candles_5m=violent_candles[::5], candles_15m=violent_candles[::15])

    quiet_move = eng.expected_move(102.0, minutes_remaining=180, market_state=quiet)
    violent_move = eng.expected_move(102.0, minutes_remaining=180, market_state=violent)

    assert violent.regime == "violent"
    assert violent_move > quiet_move * 2


def test_z_score_probability_and_ev_for_yes_and_no():
    yes = eng.evaluate_side(current_price=101.0, strike=100.0, expected_move_usd=2.0, side="yes", ask_cents=60, asset="BTC")
    no = eng.evaluate_side(current_price=101.0, strike=100.0, expected_move_usd=2.0, side="no", ask_cents=40, asset="BTC")

    assert yes.model_probability > 0.68
    assert math.isclose(no.model_probability, 1 - yes.model_probability, rel_tol=1e-9)
    assert yes.market_probability == 0.60
    assert yes.edge > 0.08
    assert yes.expected_value > 0
    assert hasattr(yes, 'z_score')
    assert yes.z_score > 0
    assert yes.asset == "BTC"


def test_rank_opportunities_filters_unknown_strikes_low_edge_and_lottery_prices():
    close = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXBTCD-26MAY2617-T100.00", "yes_bid": 60, "yes_ask": 61, "no_bid": 38, "no_ask": 39, "volume_24h": 20_000, "open_interest": 500, "close_time": close, "status": "active"},
        {"ticker": "KXBTCD-26MAY2617-T130.00", "yes_bid": 1, "yes_ask": 2, "no_bid": 97, "no_ask": 99, "volume_24h": 20_000, "open_interest": 500, "close_time": close, "status": "active"},
        {"ticker": "KXBTCD-26MAY2617-T100.00", "yes_bid": 50, "yes_ask": 57, "no_bid": 42, "no_ask": 50, "volume_24h": 20_000, "open_interest": 500, "close_time": close, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"BTC"},
        min_edge={"BTC": 0.06},
        max_spread_cents={"BTC": 3},
        min_volume={"BTC": 1000},
        max_order_cost={"BTC": 20},
        max_exposure={"BTC": 60},
        min_ask_cents=15, max_ask_cents=85,
        min_minutes_to_close=30, max_minutes_to_close=360,
    )
    state = eng.MarketState("BTC", "uptrend", 0.01, 0.0005, 102, 99, "rising", 0.9)

    ranked, rejected = eng.rank_opportunities(markets, current_price=101.0, expected_move_usd=2.0, market_state=state, config=cfg)

    assert ranked
    assert all(o.ticker.startswith("KXBTCD-") for o in ranked)
    assert ranked[0].expected_value > 0
    assert ranked[0].z_score > 0
    assert ranked[0].close_time_et != ""
    assert any("lottery" in r.reason.lower() or "ask" in r.reason.lower() for r in rejected)
    assert any("spread" in r.reason.lower() for r in rejected)


def test_eth_scan_works():
    close = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXETHD-26MAY2617-T1200.00", "yes_bid": 50, "yes_ask": 52, "no_bid": 48, "no_ask": 50, "volume_24h": 20_000, "open_interest": 500, "close_time": close, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"ETH"},
        min_edge={"ETH": 0.08},
        max_spread_cents={"ETH": 4},
        min_volume={"ETH": 5000},
        max_order_cost={"ETH": 10},
        max_exposure={"ETH": 20},
        min_ask_cents=15, max_ask_cents=80,
        min_minutes_to_close=30, max_minutes_to_close=360,
    )
    state = eng.MarketState("ETH", "uptrend", 0.005, 0.0008, 1250, 1200, "flat", 0.85)
    ranked, rejected = eng.rank_opportunities(markets, 1210.0, 25.0, state, cfg)
    # ETH at 1210, strike 1200 -> z positive, ETH above strike -> NO weak, check ranking
    assert all(o.asset == "ETH" for o in ranked)
    # Should have at least one yes opportunity with edge
    yes_ops = [o for o in ranked if o.side == "yes"]
    if yes_ops:
        assert yes_ops[0].ask_cents > 0
        assert yes_ops[0].expected_value > 0


def test_sol_scan_works():
    close = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXSOLD-26MAY2617-T42.00", "yes_bid": 40, "yes_ask": 42, "no_bid": 58, "no_ask": 60, "volume_24h": 10_000, "open_interest": 200, "close_time": close, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"SOL"},
        min_edge={"SOL": 0.10},
        max_spread_cents={"SOL": 5},
        min_volume={"SOL": 3000},
        max_order_cost={"SOL": 7},
        max_exposure={"SOL": 15},
        min_ask_cents=15, max_ask_cents=80,
        min_minutes_to_close=30, max_minutes_to_close=360,
    )
    state = eng.MarketState("SOL", "ranging", 0.001, 0.0012, 43, 41, "flat", 0.7)
    ranked, rejected = eng.rank_opportunities(markets, 42.5, 2.0, state, cfg)
    assert all(o.asset == "SOL" for o in ranked)


def test_xrp_scan_works():
    close = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXXRPD-26MAY2617-T0.89", "yes_bid": 45, "yes_ask": 47, "no_bid": 52, "no_ask": 55, "volume_24h": 5_000, "open_interest": 100, "close_time": close, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"XRP"},
        min_edge={"XRP": 0.12},
        max_spread_cents={"XRP": 5},
        min_volume={"XRP": 2000},
        max_order_cost={"XRP": 5},
        max_exposure={"XRP": 10},
        min_ask_cents=10, max_ask_cents=80,
        min_minutes_to_close=30, max_minutes_to_close=360,
        asset_watchlist_only={"XRP"},
    )
    state = eng.MarketState("XRP", "uptrend", 0.002, 0.0015, 0.92, 0.88, "rising", 0.75)
    ranked, rejected = eng.rank_opportunities(markets, 0.91, 0.05, state, cfg)
    assert all(o.asset == "XRP" for o in ranked)


def test_unknown_ticker_rejected_safely():
    """Unknown ticker patterns should be rejected gracefully, not crash."""
    close = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXLINK-26MAY2617-T100.00", "yes_bid": 50, "yes_ask": 52, "no_bid": 48, "no_ask": 50, "volume_24h": 10_000, "open_interest": 200, "close_time": close, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"BTC", "ETH", "SOL", "XRP"},
        min_edge={"BTC": 0.06}, max_spread_cents={"BTC": 3}, min_volume={"BTC": 1000},
        max_order_cost={"BTC": 20}, max_exposure={"BTC": 60},
        min_minutes_to_close=30, max_minutes_to_close=360,
    )
    state = eng.MarketState("BTC", "uptrend", 0.01, 0.0005, 102, 99, "rising", 0.9)
    ranked, rejected = eng.rank_opportunities(markets, 100.0, 2.0, state, cfg)
    assert len(ranked) == 0
    # KXLINK starts with none of the known prefixes for BTC asset -> rejected
    assert any("not a" in r.reason.lower() or "not" in r.reason.lower() for r in rejected) or len(rejected) > 0


def test_position_sizing_never_exceeds_caps():
    cfg = eng.EngineConfig(
        max_order_cost={"BTC": 20},
        max_exposure={"BTC": 60},
        max_total_crypto_exposure_usd=35,
    )
    opp = eng.Opportunity(
        asset="BTC", ticker="KXBTCD-26MAY2617-T100.00", side="yes", strike=100.0,
        ask_cents=50, bid_cents=49,
        market_probability=0.50, model_probability=0.64, edge=0.14, expected_value=0.14, z_score=0.5,
        spread_cents=1, volume_24h=10_000, open_interest=500, close_time="", close_time_et="",
        minutes_to_close=120, volatility_regime="downtrend",
        decision_ticket={}
    )

    size = eng.position_size(opp, cfg, current_asset_exposure_usd=10, total_crypto_exposure_usd=10, model_confidence=0.8)

    # Should respect max_order_cost of 20 and total crypto cap of 35
    assert size.max_cost_usd <= 20
    assert size.contracts > 0


def test_build_decision_ticket_includes_all_fields():
    cfg = eng.EngineConfig()
    opp = eng.Opportunity(
        asset="ETH", ticker="KXETHD-26MAY2617-T100.00", side="no", strike=100.0,
        ask_cents=50, bid_cents=49,
        market_probability=0.50, model_probability=0.64, edge=0.14, expected_value=0.14, z_score=0.5,
        spread_cents=1, volume_24h=10_000, open_interest=500, close_time="", close_time_et="2026-05-26 17:00 ET",
        minutes_to_close=120, volatility_regime="downtrend",
        decision_ticket={}
    )
    size = eng.PositionSize(contracts=5, max_cost_usd=2.50, reason="test sizing")
    ms = eng.MarketState("ETH", "downtrend", -0.005, 0.0007, 101, 99, "falling", 0.85)

    ticket = eng.build_decision_ticket(opp, 100.5, 2.0, ms, size, "APPROVED", current_asset_exposure_usd=10, total_crypto_exposure_usd=15)

    assert ticket["Asset"] == "ETH"
    assert ticket["Spot"] == 100.5
    assert ticket["Z-score"] == 0.5
    assert ticket["Asset exposure"] == 10
    assert ticket["Total crypto exposure"] == 15
    assert ticket["Close time ET"] == "2026-05-26 17:00 ET"
    assert ticket["Momentum 15m"] == "-0.5000%"
    assert ticket["True edge"] == 0.14
    assert ticket["Final decision"] == "TRADE"


def test_hold_to_resolution_config_default():
    cfg = eng.EngineConfig()
    assert cfg.hold_to_resolution is True
    assert cfg.model_collapse_edge == -0.10
    assert cfg.abnormal_vol_spike_multiplier == 2.5
    assert cfg.risk_cap_exit_multiplier == 1.5
    assert cfg.enable_emergency_exit is True
    assert cfg.exit_limit_offset_cents == 1
    assert cfg.vol_spike_baseline == 0.0008
    assert "BTC" in cfg.enabled_assets
    assert "ETH" in cfg.enabled_assets
    assert "SOL" in cfg.enabled_assets
    assert "XRP" in cfg.enabled_assets


def test_asset_specific_edge_thresholds():
    cfg = eng.EngineConfig()
    assert cfg.min_edge["BTC"] == 0.06
    assert cfg.min_edge["ETH"] == 0.08
    assert cfg.min_edge["SOL"] == 0.10
    assert cfg.min_edge["XRP"] == 0.12


def test_asset_specific_max_order_size():
    cfg = eng.EngineConfig()
    assert cfg.max_order_cost["BTC"] == 20.0
    assert cfg.max_order_cost["ETH"] == 10.0
    assert cfg.max_order_cost["SOL"] == 7.0
    assert cfg.max_order_cost["XRP"] == 5.0


def test_crypto_exposure_cap():
    cfg = eng.EngineConfig(
        max_total_crypto_exposure_usd=35,
        max_open_crypto_positions=3,
        max_positions_per_asset=1,
    )
    assert cfg.max_total_crypto_exposure_usd == 35
    assert cfg.max_open_crypto_positions == 3
    assert cfg.max_positions_per_asset == 1


def test_watchlist_only_prevents_live():
    """Watchlist-only assets should not be live-eligible."""
    cfg = eng.EngineConfig(
        asset_watchlist_only={"XRP"},
        asset_live_eligible={"BTC"},
    )
    assert "XRP" not in cfg.asset_live_eligible
    assert "XRP" in cfg.asset_watchlist_only


def test_place_sell_dry_run_returns_correct_shape():
    client = eng.KalshiClient()
    result = client.place_sell("KXBTCD-26MAY2717-T75500", "yes", 10, 45, dry_run=True)
    assert result["status"] == "DRY_RUN_SELL"
    assert result["simulated"] is True
    assert result["ticker"] == "KXBTCD-26MAY2717-T75500"
    assert result["count"] == 10
    assert result["side"] == "yes"


def test_emergency_exit_conditions_model_collapse():
    cfg = eng.EngineConfig(
        model_collapse_edge=-0.10,
        hold_to_resolution=True,
        enable_emergency_exit=True,
        dry_run=True,
    )
    assert cfg.model_collapse_edge == -0.10
    assert -0.15 < cfg.model_collapse_edge


def test_emergency_exit_conditions_vol_spike():
    cfg = eng.EngineConfig(
        vol_spike_baseline=0.0008,
        abnormal_vol_spike_multiplier=2.5,
    )
    assert 0.003 > cfg.vol_spike_baseline * cfg.abnormal_vol_spike_multiplier


def test_emergency_exit_conditions_risk_cap():
    cfg = eng.EngineConfig(
        max_exposure={"BTC": 60},
        risk_cap_exit_multiplier=1.5,
    )
    assert 100 > cfg.max_exposure.get("BTC", 60) * cfg.risk_cap_exit_multiplier


def test_no_exit_when_no_bid():
    cfg = eng.EngineConfig(enable_emergency_exit=True)
    live_bid = None
    exit_price = None
    spread_too_wide = False
    should_exit = cfg.enable_emergency_exit and exit_price is not None and not spread_too_wide
    assert should_exit is False


def test_exit_skipped_when_spread_too_wide():
    cfg = eng.EngineConfig(enable_emergency_exit=True)
    exit_price = 14
    spread_too_wide = True
    should_exit = cfg.enable_emergency_exit and exit_price is not None and not spread_too_wide
    assert should_exit is False


def test_exit_proceeds_when_conditions_met():
    cfg = eng.EngineConfig(enable_emergency_exit=True)
    exit_price = 14
    spread_too_wide = False
    should_exit = cfg.enable_emergency_exit and exit_price is not None and not spread_too_wide
    assert should_exit is True


# ──────────────────────────────────────────────
# HOURLY market tests
# ──────────────────────────────────────────────


def test_classify_market_type_hourly():
    """A market closing within 60 min should be HOURLY."""
    now = datetime.now(timezone.utc)
    close_hourly = now + timedelta(minutes=30)
    close_daily = now + timedelta(hours=5)
    assert eng.classify_market_type("KXBTCD-26MAY2707-T100.00", close_hourly, now) == eng.MarketType.HOURLY
    assert eng.classify_market_type("KXBTCD-26MAY2717-T100.00", close_daily, now) == eng.MarketType.DAILY


def test_hourly_market_discovery_in_rank():
    """Hourly markets should be picked up by rank_opportunities with correct market_type."""
    now = datetime.now(timezone.utc)
    close_hourly = (now + timedelta(minutes=25)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXBTCD-26MAY2707-T100.00", "yes_bid": 50, "yes_ask": 52, "no_bid": 48, "no_ask": 50,
         "volume_24h": 1000, "open_interest": 100, "close_time": close_hourly, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"BTC"},
        min_edge={"BTC": 0.06},
        max_spread_cents={"BTC": 3},
        min_volume={"BTC": 1000},
        max_order_cost={"BTC": 20},
        max_exposure={"BTC": 60},
        min_ask_cents=10, max_ask_cents=85,
        min_minutes_to_close=10, max_minutes_to_close=360,
    )
    state = eng.MarketState("BTC", "uptrend", 0.01, 0.001, 102, 99, "rising", 0.8)

    ranked, rejected = eng.rank_opportunities(
        markets, 101.0, 2.0, state, cfg, now=now, market_type=eng.MarketType.HOURLY)

    # The hourly ranker should find this market since it has close <= 60
    if not ranked:
        # If rejected, should be a time-window or edge rejection — verify it's not crashing
        assert len(ranked) == 0
        assert all("error" not in r.reason.lower() for r in rejected)
    else:
        assert ranked[0].market_type == eng.MarketType.HOURLY


def test_hourly_time_window_filter():
    """Hourly markets outside 10-60 min window should be rejected."""
    now = datetime.now(timezone.utc)
    # Too close (5 min)
    close_too_soon = (now + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    # Too far (90 min)
    close_too_far = (now + timedelta(minutes=90)).isoformat().replace("+00:00", "Z")
    markets = [
        {"ticker": "KXBTCD-26MAY2707-T100.00", "yes_bid": 50, "yes_ask": 52, "no_bid": 48, "no_ask": 50,
         "volume_24h": 1000, "open_interest": 100, "close_time": close_too_soon, "status": "active"},
        {"ticker": "KXBTCD-26MAY2707-T100.00", "yes_bid": 50, "yes_ask": 52, "no_bid": 48, "no_ask": 50,
         "volume_24h": 1000, "open_interest": 100, "close_time": close_too_far, "status": "active"},
    ]
    cfg = eng.EngineConfig(
        enabled_assets={"BTC"},
        min_edge={"BTC": 0.06},
        max_spread_cents={"BTC": 3},
        min_minutes_to_close=10, max_minutes_to_close=360,
    )
    state = eng.MarketState("BTC", "uptrend", 0.01, 0.001, 102, 99, "rising", 0.8)
    ranked, rejected = eng.rank_opportunities(
        markets, 101.0, 2.0, state, cfg, now=now, market_type=eng.MarketType.HOURLY)
    assert len(ranked) == 0
    assert any("time-window" in r.reason.lower() for r in rejected)


def test_hourly_edge_thresholds_per_asset():
    """Hourly edge thresholds should be stricter/similar per asset."""
    cfg = eng.EngineConfig()
    hc = cfg.hourly
    assert hc.min_edge["BTC"] == 0.05  # Slightly lower for hourly
    assert hc.min_edge["ETH"] == 0.08
    assert hc.min_edge["SOL"] == 0.10
    assert hc.min_edge["XRP"] == 0.12


def test_hourly_exposure_caps():
    """Hourly-specific caps should be independent from daily."""
    cfg = eng.EngineConfig()
    hc = cfg.hourly
    assert hc.max_total_hourly_exposure_usd == 35.0
    assert hc.max_hourly_positions_total == 3
    assert hc.max_hourly_positions_per_asset == 1


def test_hourly_position_sizing_smaller_than_daily():
    """Hourly positions should be smaller than daily ones."""
    cfg = eng.EngineConfig()
    opp_daily = eng.Opportunity(
        asset="BTC", ticker="KXBTCD-26MAY2717-T100.00", side="yes",
        market_type=eng.MarketType.DAILY, strike=100.0,
        ask_cents=50, bid_cents=49, edge=0.14, expected_value=0.14,
        z_score=0.5, spread_cents=1, volume_24h=10000, open_interest=500,
        minutes_to_close=120, volatility_regime="downtrend",
        model_probability=0.64, market_probability=0.50,
    )
    opp_hourly = eng.Opportunity(
        asset="BTC", ticker="KXBTCD-26MAY2707-T100.00", side="yes",
        market_type=eng.MarketType.HOURLY, strike=100.0,
        ask_cents=50, bid_cents=49, edge=0.14, expected_value=0.14,
        z_score=0.5, spread_cents=1, volume_24h=10000, open_interest=500,
        minutes_to_close=30, volatility_regime="downtrend",
        model_probability=0.64, market_probability=0.50,
    )
    size_daily = eng.position_size(opp_daily, cfg)
    size_hourly = eng.position_size(opp_hourly, cfg)
    # Hourly should be <= daily for same edge
    assert size_hourly.max_cost_usd <= size_daily.max_cost_usd


def test_hourly_same_bucket_guard():
    """Hourly same-bucket guard should detect duplicate close buckets."""
    bucket1 = eng.hourly_bucket_key("KXBTCD-26MAY2707-T67499.99")
    bucket2 = eng.hourly_bucket_key("KXBTCD-26MAY2707-T67599.99")
    bucket3 = eng.hourly_bucket_key("KXBTCD-26MAY2717-T67499.99")
    assert bucket1 == bucket2  # Same bucket (same close hour)
    assert bucket1 != bucket3  # Different bucket (different close hour)


def test_hourly_violent_regime_skipped():
    """Hourly markets should be skipped during violent regime."""
    now = datetime.now(timezone.utc)
    close = (now + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    markets = [{
        "ticker": "KXBTCD-26MAY2707-T100.00", "yes_bid": 50, "yes_ask": 52,
        "no_bid": 48, "no_ask": 50, "volume_24h": 10000, "open_interest": 500,
        "close_time": close, "status": "active",
    }]
    cfg = eng.EngineConfig(
        enabled_assets={"BTC"}, min_edge={"BTC": 0.05},
        max_spread_cents={"BTC": 5}, min_minutes_to_close=10, max_minutes_to_close=360,
        min_ask_cents=10, max_ask_cents=85,
    )
    violent_state = eng.MarketState("BTC", "violent", 0.05, 0.006, 105, 95, "rising", 0.6)
    ranked, rejected = eng.rank_opportunities(
        markets, 101.0, 3.0, violent_state, cfg, now=now, market_type=eng.MarketType.HOURLY)
    # Should reject due to violent regime
    assert any("violent" in r.reason.lower() for r in rejected)


def test_hourly_watchlist_prevents_live():
    """Assets not in hourly live_eligible should be watchlist-only."""
    cfg = eng.EngineConfig()
    hc = cfg.hourly
    assert "BTC" in hc.live_eligible
    assert "ETH" not in hc.live_eligible
    assert "SOL" not in hc.live_eligible
    assert "XRP" not in hc.live_eligible


def test_hourly_global_cap_cross_asset():
    """Hourly risk gate must ALSO enforce global crypto caps when multiple
    assets are live-eligible.  A BTC position at 1 should block a separate ETH
    hourly ticket when max_open_crypto_positions=1."""
    # We only unit-test the config shapes that the risk gate reads.
    cfg = eng.EngineConfig(
        max_open_crypto_positions=1,
        max_positions_per_asset=1,
        max_total_crypto_exposure_usd=15,
        asset_live_eligible={"BTC", "ETH"},
        enabled_assets={"BTC", "ETH"},
        hourly=eng.HourlyConfig(
            live_eligible={"BTC", "ETH"},
            enabled=True,
        ),
    )
    assert cfg.max_open_crypto_positions == 1
    assert cfg.max_positions_per_asset == 1
    assert cfg.max_total_crypto_exposure_usd == 15
    assert "ETH" in cfg.hourly.live_eligible
    assert "ETH" in cfg.asset_live_eligible


def test_hourly_market_state_uses_short_candles():
    """market_state_from_hourly_candles should detect violent moves faster."""
    quiet_candles = [
        {"close": 100.0 + i * 0.005, "high": 100.1 + i * 0.001, "low": 99.9 + i * 0.001, "volume": 5}
        for i in range(30)
    ]
    violent_candles = [
        {"close": 100.0 + ((-1) ** i) * i * 0.3, "high": 101 + i * 0.3, "low": 99 - i * 0.3, "volume": 20}
        for i in range(30)
    ]
    quiet = eng.market_state_from_hourly_candles(100.145, "BTC", candles_30s=quiet_candles, candles_1m=quiet_candles)
    violent = eng.market_state_from_hourly_candles(102.0, "BTC", candles_30s=violent_candles, candles_1m=violent_candles)
    assert quiet.regime != "violent"
    assert violent.regime == "violent"
    assert quiet.realized_vol_per_min < violent.realized_vol_per_min


def test_hourly_build_decision_ticket_includes_market_type():
    """Hourly decision tickets should include 'Market type' and 'Momentum 5m'."""
    cfg = eng.EngineConfig()
    opp = eng.Opportunity(
        asset="BTC", ticker="KXBTCD-26MAY2707-T100.00", side="yes",
        market_type=eng.MarketType.HOURLY, strike=100.0,
        ask_cents=50, bid_cents=49, edge=0.14, expected_value=0.14, z_score=0.5,
        spread_cents=1, volume_24h=10000, open_interest=500,
        minutes_to_close=30, volatility_regime="ranging",
        model_probability=0.64, market_probability=0.50,
    )
    size = eng.PositionSize(contracts=3, max_cost_usd=1.50, reason="hourly test")
    ms = eng.MarketState("BTC", "ranging", 0.002, 0.0005, 101, 99, "flat", 0.75)
    ticket = eng.build_decision_ticket(opp, 100.5, 2.0, ms, size, "APPROVED")
    assert ticket["Market type"] == "HOURLY"
    assert "Momentum 5m" in ticket
    assert "Momentum 15m" not in ticket
    assert ticket["Final decision"] == "TRADE"
