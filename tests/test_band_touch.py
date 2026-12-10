"""Section 260: strict 1-minute Bollinger band TOUCH entries."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from trading_engine import nodes, playbook as PB

NY = ZoneInfo("America/New_York")


def test_touch_is_the_only_window_inside_its_hours():
    at = datetime(2026, 10, 5, 10, 30, tzinfo=NY)
    for bull in (True, False):
        assert PB.window_for_direction(bull, at).name == "BAND_TOUCH"
    assert PB.window_for(datetime(2026, 10, 5, 9, 35, tzinfo=NY)) is None
    w = PB.window_by_playbook("BAND_TOUCH")
    assert w.allows_tier("TOUCH") and not w.allows_tier("CLEAN") and not w.allows_tier("STRICT")


def test_touch_stop_is_minus_20_unless_the_engine_stop_is_set(monkeypatch):
    d = (30.0, -20.0, -13.0)
    monkeypatch.setattr(PB, "ENGINE_STOP_PCT", None)
    assert PB.thresholds_for("BAND_TOUCH:TOUCH", d)[1] == -20.0
    monkeypatch.setattr(PB, "ENGINE_STOP_PCT", -12.0)
    assert PB.thresholds_for("BAND_TOUCH:TOUCH", d)[1] == -12.0


def _bars(closes):
    return pd.DataFrame({"Close": closes})


def _feed(monkeypatch, closes, spot):
    monkeypatch.setattr(nodes, "fetch_qqq_bars", lambda **k: _bars(closes))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: spot)
    import trading_engine.data_feed as df
    monkeypatch.setattr(df, "_tradier_quote", lambda s: {"last": spot})


def test_lower_and_upper_touch_and_inside(monkeypatch):
    closes = [750.0 + (0.1 if i % 2 else -0.1) for i in range(20)]     # sd ~0.103
    _feed(monkeypatch, closes, 749.70)
    assert nodes._band_touch()["touch"] == "LOWER"
    _feed(monkeypatch, closes, 750.30)
    assert nodes._band_touch()["touch"] == "UPPER"
    _feed(monkeypatch, closes, 750.05)
    assert nodes._band_touch()["touch"] is None


def test_too_few_bars_is_no_signal(monkeypatch):
    _feed(monkeypatch, [750.0] * 5, 740.0)
    assert nodes._band_touch() is None


def test_exits_never_cross_to_the_natural_by_default():
    from trading_engine import tradier_orders as t
    assert t.MID_STOPS is True and t.MID_EXIT_FALLBACK is True and t.MID_MAX_STEPS == 3   # live defaults


# --- Exit order on the engine's own positions (section 261) ---------------

from trading_engine.broker import MockBrokerClient, MockSpreadPosition  # noqa: E402


def _run_exit(monkeypatch, playbook, value, band_spot=None, tp=None, force=False):
    monkeypatch.setattr(nodes, "is_past_force_close", lambda *a, **k: force)
    monkeypatch.setattr(nodes, "_is_within_opening_warmup", lambda: True)   # no re-entry
    monkeypatch.setattr(nodes, "_stop_confirmed", lambda *a: True)
    monkeypatch.setattr(PB, "ENGINE_TAKE_PROFIT_PCT", tp)
    monkeypatch.setattr(PB, "ENGINE_STOP_PCT", -20.0)
    band = None if band_spot is None else {"spot": band_spot, "mid": 750.0, "upper": 751.0,
                                            "lower": 749.0, "touch": None}
    monkeypatch.setattr(nodes, "_band_touch", lambda: band)
    pos = MockSpreadPosition(strategy="BULL_CALL_SPREAD", underlying="QQQ", quantity=1,
                             long_strike=746.0, short_strike=750.0, entry_net_debit=2.00,
                             current_net_value=value, playbook=playbook)
    broker = MockBrokerClient(position=pos)
    return nodes.execution_risk_agent({}, broker)


def test_engine_take_profit_fires_before_the_sma_target(monkeypatch):
    out = _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.60, band_spot=748.0, tp=25.0)
    assert out.get("exit_reason") == "TAKE_PROFIT"


def test_sma_target_books_a_touch_position(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_MIN_PROFIT_PCT", 0.0)
    out = _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.10, band_spot=750.2)
    assert out.get("exit_reason") == "TAKE_PROFIT"


def test_touch_position_holds_between_stop_and_target(monkeypatch):
    out = _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.10, band_spot=749.5)
    assert not out.get("exit_reason")


def test_retired_window_position_still_gets_the_stop(monkeypatch):
    out = _run_exit(monkeypatch, "MORNING_DRIFT:CLEAN", 1.40)      # -30%
    assert out.get("exit_reason") == "STOP_LOSS"


def test_force_close_beats_everything(monkeypatch):
    out = _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.60, band_spot=748.0, tp=25.0, force=True)
    assert out.get("exit_reason") == "FORCE_CLOSE"


def test_sma_exit_waits_for_the_minimum_profit(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_MIN_PROFIT_PCT", 10.0)
    # +0.5% at the 20-SMA: below the floor, keep holding (the 10-05 12:22 case)
    assert not _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.01, band_spot=750.2).get("exit_reason")
    # +15% at the 20-SMA: books
    assert _run_exit(monkeypatch, "BAND_TOUCH:TOUCH", 2.30, band_spot=750.2).get("exit_reason") == "TAKE_PROFIT"


def test_min_profit_row_is_on_the_qqq_card():
    from trading_engine import settings_overrides as so
    s = so.BY_KEY["TRADING_BAND_TOUCH_MIN_PROFIT_PCT"]
    assert (s.book, s.order, s.default) == ("qqq", 71, "20")


def test_strike_placement_itm_and_atm(monkeypatch):
    w = PB.window_by_playbook("BAND_TOUCH")
    width = w.width
    monkeypatch.setattr(PB, "BAND_TOUCH_ATM", False)
    assert PB.strikes_for(w, 753.0, True) == (753.0 - width, 753.0)        # call: ITM long, ATM short
    assert PB.strikes_for(w, 754.0, False) == (754.0 + width, 754.0)       # put: ITM long, ATM short
    monkeypatch.setattr(PB, "BAND_TOUCH_ATM", True)
    assert PB.strikes_for(w, 753.0, True) == (753.0, 753.0 + width)        # call: ATM long, OTM short
    assert PB.strikes_for(w, 754.0, False) == (754.0, 754.0 - width)       # put: ATM long, OTM short
    from trading_engine import settings_overrides as so
    s = so.BY_KEY["TRADING_BAND_TOUCH_ATM"]
    assert (s.book, s.order, s.default, s.kind) == ("qqq", 45, "true", "bool")


def test_trend_check_blocks_fading_a_trend(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_TREND_CHECK", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_TREND_MIN", 0.25)
    rising, falling, flat = {"slope": 0.60}, {"slope": -0.60}, {"slope": 0.10}
    assert nodes.trend_refusal(False, rising)            # put into a rising market: refused
    assert nodes.trend_refusal(True, rising) is None     # call with the trend: allowed
    assert nodes.trend_refusal(True, falling)            # call into a falling market: refused
    assert nodes.trend_refusal(False, falling) is None
    assert nodes.trend_refusal(False, flat) is None      # no real trend: both allowed
    monkeypatch.setattr(nodes, "BAND_TOUCH_TREND_CHECK", False)
    assert nodes.trend_refusal(False, rising) is None    # off: never refuses


def test_band_reports_the_sma_slope(monkeypatch):
    closes = [750.0 + 0.05 * i for i in range(90)]       # steady rise
    _feed(monkeypatch, closes, closes[-1])
    b = nodes._band_touch()
    assert b["slope"] is not None and b["slope"] > 0.5



def test_macro_gate_mirrors_for_puts(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_MACRO_GATE", True)
    monkeypatch.setattr(nodes, "_qqq_news_verdict", lambda: None)
    assert nodes.macro_refusal(True, {"tnx_change_bps": 3.0, "oil_change_pct": 0.0})       # yields up: no call
    assert nodes.macro_refusal(True, {"tnx_change_bps": 0.0, "oil_change_pct": 0.8})       # oil up: no call
    assert nodes.macro_refusal(True, {"tnx_change_bps": -1.0, "oil_change_pct": -0.2}) is None
    assert nodes.macro_refusal(False, {"tnx_change_bps": -3.0, "oil_change_pct": 0.0})     # yields down: no put
    assert nodes.macro_refusal(False, {"tnx_change_bps": 3.0, "oil_change_pct": 0.8}) is None
    monkeypatch.setattr(nodes, "_qqq_news_verdict", lambda: "VERY_BEARISH")
    assert nodes.macro_refusal(True, {}) and nodes.macro_refusal(False, {}) is None
    monkeypatch.setattr(nodes, "BAND_TOUCH_MACRO_GATE", False)
    assert nodes.macro_refusal(True, {"tnx_change_bps": 9.0}) is None


def test_macd_check_wants_the_histogram_turning(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_MACD_CHECK", True)
    turning_up = {"macd_hist": -0.05, "macd_hist_prev": -0.08}
    still_down = {"macd_hist": -0.09, "macd_hist_prev": -0.06}
    assert nodes.macd_refusal(True, turning_up) is None
    assert nodes.macd_refusal(True, still_down)
    assert nodes.macd_refusal(False, still_down) is None
    assert nodes.macd_refusal(False, turning_up)


def test_band_reports_macd(monkeypatch):
    closes = [750.0 + (0.1 if i % 3 else -0.1) for i in range(60)]
    _feed(monkeypatch, closes, closes[-1])
    b = nodes._band_touch()
    assert b["macd_hist"] is not None and b["macd_hist_prev"] is not None


def test_fast_day_widens_the_band_only_when_on_and_only_on_a_fast_window(monkeypatch):
    calm = [750.0 + (0.1 if i % 2 else -0.1) for i in range(30)]        # span 0.027%
    fast = [750.0 + i * 0.2 for i in range(30)]                         # span ~0.77%
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD", 2.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_VOL_PCT", 0.35)
    monkeypatch.setattr(nodes, "BAND_TOUCH_VOL_BARS", 30)
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD_HI", 0.0)                 # off: old band
    assert nodes.effective_band_sd(pd.Series(fast)) == 2.0
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD_HI", 3.0)
    assert nodes.effective_band_sd(pd.Series(fast)) == 3.0
    assert nodes.effective_band_sd(pd.Series(calm)) == 2.0
    assert nodes.effective_band_sd(pd.Series(fast[:10])) == 2.0         # too few bars
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD_HI", 1.5)                 # never narrower
    assert nodes.effective_band_sd(pd.Series(fast)) == 2.0


def test_fast_day_band_moves_the_touch_level(monkeypatch):
    closes = [750.0 + i * 0.2 for i in range(30)]
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD_HI", 0.0)
    _feed(monkeypatch, closes, 757.5)
    narrow = nodes._band_touch()
    monkeypatch.setattr(nodes, "BAND_TOUCH_SD_HI", 3.0)
    wide = nodes._band_touch()
    assert wide["upper"] > narrow["upper"] and wide["lower"] < narrow["lower"]


def test_afternoon_width_switches_at_pm_from(monkeypatch):
    from dataclasses import replace
    from datetime import datetime, time
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(PB, "BAND_TOUCH_ATM", False)
    w = replace(PB.window_by_playbook("BAND_TOUCH"), width=3.0, width_pm=2.0, pm_from=time(13, 0))
    ny = ZoneInfo("America/New_York")
    am, pm = datetime(2026, 11, 5, 12, 59, tzinfo=ny), datetime(2026, 11, 5, 13, 0, tzinfo=ny)
    assert PB.strikes_for(w, 753.0, True, am) == (750.0, 753.0)
    assert PB.strikes_for(w, 753.0, True, pm) == (751.0, 753.0)
    assert PB.strikes_for(w, 754.0, False, pm) == (756.0, 754.0)
    assert PB.strikes_for(w, 753.0, True) == (750.0, 753.0)            # no time = morning width
    one = replace(w, width_pm=None)
    assert PB.strikes_for(one, 753.0, True, pm) == (750.0, 753.0)      # no afternoon width = one width


def test_afternoon_width_settings_are_on_the_qqq_card():
    from trading_engine import settings_overrides as so
    assert so.BY_KEY["TRADING_BAND_TOUCH_WIDTH"].default == "2"
    assert (so.BY_KEY["TRADING_BAND_TOUCH_WIDTH_PM"].book, so.BY_KEY["TRADING_BAND_TOUCH_WIDTH_PM"].default) == ("qqq", "2")
    assert so.BY_KEY["TRADING_BAND_TOUCH_PM_FROM"].default == "13:00"


def test_vix_ceiling_is_a_qqq_card_setting():
    from trading_engine import settings_overrides as so
    st = so.BY_KEY["TRADING_VIX_LEVEL_MAX"]
    assert (st.book, st.default, st.kind) == ("qqq", "22", "float")
    assert so.validate("TRADING_VIX_LEVEL_MAX", "20") == "20" or so.validate("TRADING_VIX_LEVEL_MAX", "20") == "20.0"
    import pytest
    with pytest.raises(ValueError):
        so.validate("TRADING_VIX_LEVEL_MAX", "500")


def test_calls_on_fade_puts_from_regime_calls_from_lower_touch(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALLS_ON_FADE", True)
    # regime says CALL but price is not at the lower band: no call
    assert nodes.entry_touch({"touch": None, "ema_signal": "CALL"}) is None
    # lower-band touch with no regime signal: a call (the bounce)
    assert nodes.entry_touch({"touch": "LOWER", "ema_signal": None}) == "LOWER"
    # regime PUT wins whatever the band says; an upper touch alone is not a put
    assert nodes.entry_touch({"touch": None, "ema_signal": "PUT"}) == "UPPER"
    assert nodes.entry_touch({"touch": "UPPER", "ema_signal": None}) is None
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALLS_ON_FADE", False)
    assert nodes.entry_touch({"touch": None, "ema_signal": "CALL"}) == "LOWER"


def test_calls_on_fade_trend_check_guards_calls_only(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_REGIME", 2)
    monkeypatch.setattr(nodes, "BAND_TOUCH_TREND_CHECK", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALLS_ON_FADE", True)
    falling, rising = {"slope": -1.0}, {"slope": 1.0}
    assert nodes.trend_refusal(True, falling)          # no call into a falling market
    assert nodes.trend_refusal(False, rising) is None   # regime put is not second-guessed


def test_regime_waits_for_enough_bars_instead_of_the_plain_turn(monkeypatch):
    closes = [700.0 - 0.5 * i for i in range(19)] + [688.0, 695.0, 708.0]   # 22 bars: fell, then turned up
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_BARS", 5)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MIN", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_VWAP_SLOPE_BARS", 0)
    _feed(monkeypatch, closes, 708.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_REGIME", 0)
    assert nodes._band_touch()["ema_signal"] == "CALL"      # the plain turn fires
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_REGIME", 2)
    assert nodes._band_touch()["ema_signal"] is None         # 22 < 20 + 5 + 2 bars: regime not ready


def test_sma_slope_window_is_separate_from_the_ema_window(monkeypatch):
    # 40 bars: flat, then a rise over the last 3 only -> EMA window 8 sees a rising 20-SMA either way,
    # but a 1-bar SMA test must read the SMA from fewer bars back than the 8-bar one.
    closes = [700.0] * 30 + [700.0, 700.4, 700.9, 701.5, 702.2, 703.0, 703.9, 704.9, 706.0, 707.2]
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_REGIME", 2)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_BARS", 5)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_GAP", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MIN", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_VWAP_SLOPE_BARS", 0)
    _feed(monkeypatch, closes, 707.2)
    for sb in (0, 3):
        monkeypatch.setattr(nodes, "BAND_TOUCH_SMA_SLOPE_BARS", sb)
        assert nodes._band_touch()["ema_signal"] == "CALL"


def test_addq_gate_refuses_puts_into_positive_breadth_and_calls_into_negative(monkeypatch):
    from trading_engine import nodes
    up = {"breadth_net_ratio": 0.45}     # +0.45, Friday 10:00
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_ENTRY_MIN", 0.0)
    down = {"breadth_net_ratio": -0.45}
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_LEVEL", 0.0)
    assert nodes.addq_refusal(False, up) is None            # off by default
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_LEVEL", 0.3)
    assert nodes.addq_refusal(False, up) is not None        # put into net-positive breadth
    assert nodes.addq_refusal(True, up) is None
    assert nodes.addq_refusal(True, down) is not None       # call into net-negative breadth
    assert nodes.addq_refusal(False, down) is None
    assert nodes.addq_refusal(False, {}) is None            # a missing reading never blocks


def test_addq_direction_gate_needs_rising_for_calls_and_falling_for_puts(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_LEVEL", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_ENTRY_MIN", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_SLOPE_MIN", 0.01)
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_SLOPE_MINUTES", 0.0)
    flat_down = {"breadth_net_ratio": -0.11, "breadth_ratio_ago": -0.10}
    assert nodes.addq_refusal(False, {"breadth_net_ratio": 0.0}) is None   # off
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_SLOPE_MINUTES", 30.0)
    rising = {"breadth_net_ratio": -0.05, "breadth_ratio_ago": -0.15}
    falling = {"breadth_net_ratio": -0.20, "breadth_ratio_ago": -0.10}
    assert nodes.addq_refusal(True, rising) is None
    assert nodes.addq_refusal(False, rising) is not None      # put while ADDQ climbs
    assert nodes.addq_refusal(False, falling) is None
    assert nodes.addq_refusal(True, falling) is not None      # call while ADDQ drops
    assert nodes.addq_refusal(False, flat_down) is not None   # -0.01 is inside the dead band
    assert nodes.addq_refusal(True, {"breadth_net_ratio": 0.1}) is not None   # no history yet


def test_state_schema_carries_every_key_the_gates_read():
    from trading_engine.state import TradingState
    for k in ("breadth_net_ratio", "breadth_ratio_ago"):
        assert k in TradingState.__annotations__


def test_premarket_flag_is_passed_to_the_bar_fetch(monkeypatch):
    from trading_engine import nodes
    seen = {}
    closes = [700.0 + 0.1 * i for i in range(40)]
    monkeypatch.setattr(nodes, "fetch_qqq_bars", lambda **k: (seen.update(k), _bars(closes))[1])
    monkeypatch.setattr(nodes, "BAND_TOUCH_PREMARKET", True)
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: 704.0)
    nodes._band_touch()
    assert seen.get("prepost") is True


def test_vwap_gate_stops_applying_after_the_cutoff(monkeypatch):
    from datetime import datetime
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_VWAP_UNTIL", "00:00")
    assert nodes._vwap_gate_active() is False or datetime.now(nodes.NY).time().hour == 0
    monkeypatch.setattr(nodes, "BAND_TOUCH_VWAP_UNTIL", "23:59")
    assert nodes._vwap_gate_active() is True


def test_put_cutoff_blocks_puts_only(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_END", "00:00")
    assert nodes.put_cutoff_refusal(True) is None                 # calls never blocked
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_END", "23:59")
    assert nodes.put_cutoff_refusal(False) is None


def test_extreme_filter_blocks_chasing_calls_at_the_high_and_puts_at_the_low(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_EXTREME_PCT", 0.0)
    assert nodes.extreme_refusal(True, {"range_pos": 95.0, "day_range": 5.0}) is None     # off
    monkeypatch.setattr(nodes, "BAND_TOUCH_EXTREME_PCT", 10.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EXTREME_MIN_RANGE", 1.5)
    assert nodes.extreme_refusal(True, {"range_pos": 93.0, "day_range": 5.0})      # 12:55 call
    assert nodes.extreme_refusal(False, {"range_pos": 8.0, "day_range": 5.0})      # 10:33 put
    assert nodes.extreme_refusal(True, {"range_pos": 89.0, "day_range": 5.0}) is None   # 12:26 winner
    assert nodes.extreme_refusal(False, {"range_pos": 17.0, "day_range": 5.0}) is None  # 09:59 winner
    assert nodes.extreme_refusal(True, {"range_pos": 95.0, "day_range": 0.8}) is None   # range too small
    assert nodes.extreme_refusal(True, {}) is None


def test_band_touch_reports_the_position_in_the_regular_session_range(monkeypatch):
    from trading_engine import nodes
    idx = pd.date_range("2026-11-30 04:00", periods=400, freq="1min", tz="America/New_York")
    closes = [650.0 + 0.01 * i for i in range(400)]
    bars = pd.DataFrame({"Close": closes, "High": [c + 0.1 for c in closes],
                         "Low": [c - 0.1 for c in closes]}, index=idx)
    monkeypatch.setattr(nodes, "fetch_qqq_bars", lambda **k: bars)
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: closes[-1])
    import trading_engine.data_feed as df
    monkeypatch.setattr(df, "_tradier_quote", lambda s: {"last": closes[-1]})
    tb = nodes._band_touch()
    reg_lo = min(c - 0.1 for c, t in zip(closes, idx) if t.time() >= pd.Timestamp("09:30").time())
    assert tb["day_range"] > 0 and 0 <= tb["range_pos"] <= 100
    assert abs((closes[-1] - reg_lo) - tb["range_pos"] / 100 * tb["day_range"]) < 0.5


def test_addq_entry_min_needs_real_breadth_in_the_trade_direction(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_LEVEL", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_SLOPE_MINUTES", 0.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_ADDQ_ENTRY_MIN", 0.10)
    flat, up, down = {"breadth_net_ratio": -0.01}, {"breadth_net_ratio": 0.13}, {"breadth_net_ratio": -0.2}
    assert nodes.addq_refusal(False, flat) is not None      # Dec 1 10:15 put at -0.01
    assert nodes.addq_refusal(False, up) is not None        # Dec 1 10:12 put at +0.13
    assert nodes.addq_refusal(False, down) is None
    assert nodes.addq_refusal(True, flat) is not None
    assert nodes.addq_refusal(True, up) is None
    assert nodes.addq_refusal(True, {}) is None             # a missing reading never blocks


def test_extreme_filter_is_skipped_when_breadth_is_strong(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_EXTREME_PCT", 10.0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EXTREME_ADDQ_EXEMPT", 0.15)
    tb = {"range_pos": 98.0, "day_range": 5.0}
    assert nodes.extreme_refusal(True, tb, {"breadth_net_ratio": 0.10})        # weak breadth: still refused
    assert nodes.extreme_refusal(True, tb, {"breadth_net_ratio": 0.20}) is None  # Dec 1 afternoon, ADDQ +0.15..+0.23
    assert nodes.extreme_refusal(True, tb, {}) 
    low = {"range_pos": 3.0, "day_range": 5.0}
    assert nodes.extreme_refusal(False, low, {"breadth_net_ratio": -0.2}) is None
    assert nodes.extreme_refusal(False, low, {"breadth_net_ratio": 0.2})


def test_put_needs_qqq_own_downtrend_and_sma(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_TREND_MINUTES", 30)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_SMA", True)
    # Dec 3 10:40 ET: put at 668.66, QQQ 667.36 thirty minutes earlier, 20-SMA 668.72
    assert nodes.put_trend_refusal(False, {"spot": 668.66, "px_ago": 667.36, "mid": 668.72})
    assert nodes.put_trend_refusal(False, {"spot": 666.0, "px_ago": 667.36, "mid": 665.0})     # below ago, above SMA
    assert nodes.put_trend_refusal(False, {"spot": 664.0, "px_ago": 667.36, "mid": 665.0}) is None
    assert nodes.put_trend_refusal(False, {"spot": 664.0, "px_ago": None, "mid": 665.0})       # no history: no put
    assert nodes.put_trend_refusal(True, {"spot": 668.66, "px_ago": 667.36, "mid": 668.72}) is None  # calls unaffected
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_TREND_MINUTES", 0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_SMA", False)
    assert nodes.put_trend_refusal(False, {"spot": 668.66, "px_ago": 667.36, "mid": 668.72}) is None  # off


def test_call_trend_ok_needs_price_above_ago_and_sma(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALL_TREND_MINUTES", 30)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_TREND_MINUTES", 0)
    up = {"spot": 670.0, "px_up_ago": 667.0, "mid": 668.0}
    assert nodes.call_trend_ok(True, up)
    assert not nodes.call_trend_ok(False, up)
    assert not nodes.call_trend_ok(True, {**up, "mid": 671.0})
    assert not nodes.call_trend_ok(True, {**up, "px_up_ago": 671.0})
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALL_TREND_MINUTES", 0)
    assert not nodes.call_trend_ok(True, up)


def test_put_refused_above_session_open(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_OPEN", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_TREND_MINUTES", 0)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_SMA", False)
    assert nodes.put_trend_refusal(False, {"spot": 673.0, "day_open": 666.0})
    assert not nodes.put_trend_refusal(False, {"spot": 665.0, "day_open": 666.0})
    assert not nodes.put_trend_refusal(True, {"spot": 673.0, "day_open": 666.0})


def test_call_refused_below_session_open(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALL_ABOVE_OPEN", True)
    assert nodes.call_open_refusal(True, {"spot": 656.0, "day_open": 660.0})
    assert not nodes.call_open_refusal(True, {"spot": 661.0, "day_open": 660.0})
    assert not nodes.call_open_refusal(False, {"spot": 656.0, "day_open": 660.0})


def test_put_downtrend_skips_addq_like_the_call_uptrend(monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_TREND_MINUTES", 30)
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_SMA", True)
    assert nodes.call_trend_ok(False, {})
    monkeypatch.setattr(nodes, "BAND_TOUCH_PUT_BELOW_SMA", False)
    assert not nodes.call_trend_ok(False, {})


def test_midday_pause_only_when_the_day_is_losing(monkeypatch):
    from trading_engine import equity
    from datetime import datetime
    class _D(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 4, 12, 45, tzinfo=tz)
    monkeypatch.setattr(equity, "datetime", _D)
    monkeypatch.setattr(equity, "MIDDAY_PAUSE_FROM", "12:30")
    monkeypatch.setattr(equity, "MIDDAY_PAUSE_TO", "13:30")
    monkeypatch.setattr(equity, "realized_today", lambda: -20.0)
    assert equity.midday_pause_active()
    monkeypatch.setattr(equity, "realized_today", lambda: 15.0)
    assert not equity.midday_pause_active()
    monkeypatch.setattr(equity, "MIDDAY_PAUSE_FROM", "")
    monkeypatch.setattr(equity, "realized_today", lambda: -20.0)
    assert not equity.midday_pause_active()


def test_quote_recorder_writes_real_spread_quotes_and_never_raises(monkeypatch, tmp_path):
    import json
    from trading_engine import quote_recorder as qr, tradier_orders
    q = {"A": {"bid": 2.0, "ask": 2.1}, "B": {"bid": 1.2, "ask": 1.3}}
    sq = qr.spread_quote(q, "A", "B")
    assert sq["bid"] == 0.7 and sq["ask"] == 0.9 and sq["mid"] == 0.8      # long bid - short ask, long ask - short bid
    assert qr.spread_quote({"A": q["A"]}, "A", "B") is None                  # a missing leg is unquoted
    assert qr.spread_quote({"A": {"bid": 2.1, "ask": 2.0}, "B": q["B"]}, "A", "B") is None   # crossed
    path = tmp_path / "quotes.jsonl"
    monkeypatch.setattr(qr, "PATH", str(path))
    monkeypatch.setattr(tradier_orders, "quotes", lambda syms: {s: {"bid": 1.0, "ask": 1.1} for s in syms})
    from datetime import datetime
    from zoneinfo import ZoneInfo
    mid_day = datetime(2026, 12, 4, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    qr.record({"spot": 656.7, "ema_signal": "CALL"}, mid_day)
    row = json.loads(path.read_text().splitlines()[0])
    assert row["spot"] == 656.7 and row["signal"] == "CALL" and "call" in row and "put" in row
    assert row["call"]["long"] != row["call"]["short"]
    monkeypatch.setattr(tradier_orders, "quotes", lambda syms: (_ for _ in ()).throw(RuntimeError("down")))
    qr.record({"spot": 656.7}, mid_day)                                      # a quote outage never raises
    monkeypatch.setattr(qr, "ENABLED", False)
    qr.record({"spot": 656.7}, mid_day)
    assert len(path.read_text().splitlines()) == 1
