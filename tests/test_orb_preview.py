"""ORB preview: pure rules, tagging of filters, one signal a day, exits, and that nothing can raise."""
from trading_engine import orb_preview as O


def bar(t, o, h, l, c, v=1000):
    return {"time": f"2026-12-10T{t}:00", "open": o, "high": h, "low": l, "close": c, "volume": v}


RANGE = [bar("09:30", 650, 651, 649.5, 650.5), bar("09:35", 650.5, 651.2, 650, 651), bar("09:40", 651, 651.5, 650.2, 650.8)]
CTX = {"atr14": 6.0, "atr10": 6.0, "prior_range": 4.0}      # OR width 2.0 -> ratio 0.33 (inside 0.20-0.55)


def test_breakout_above_range_and_vwap_is_a_call_with_filters_tagged():
    bars = RANGE + [bar("09:45", 651, 652.5, 651, 652.4)]
    st, ev = O.step(bars, CTX, {"day": "2026-12-10"})
    sig = [e for e in ev if e["kind"] == "signal"][0]
    assert sig["side"] == "CALL" and sig["stop_level"] == 649.5
    assert sig["filter_C_width"] is True and sig["filter_B_prior_lt_atr10"] is True
    assert abs(sig["or_width_over_atr14"] - 2.0 / 6.0) < 1e-3


def test_breakdown_is_a_put_and_wide_range_fails_filter_c():
    bars = RANGE + [bar("09:45", 650, 650.1, 648.5, 648.6)]
    st, ev = O.step(bars, {"atr14": 3.0, "atr10": 3.0, "prior_range": 5.0}, {"day": "d"})
    sig = ev[0]
    assert sig["side"] == "PUT" and sig["filter_C_width"] is False and sig["filter_B_prior_lt_atr10"] is False


def test_inside_range_no_signal_and_one_signal_a_day():
    st, ev = O.step(RANGE + [bar("09:45", 650.5, 651.2, 650.3, 650.9)], CTX, {"day": "d"})
    assert ev == []
    bars = RANGE + [bar("09:45", 651, 652.5, 651, 652.4), bar("09:50", 652.4, 654, 652, 653.9)]
    st, ev = O.step(bars, CTX, {"day": "d"})
    assert sum(e["kind"] == "signal" for e in ev) == 1


def test_no_signal_after_the_entry_window():
    bars = RANGE + [bar("09:45", 650.5, 651.2, 650.3, 650.9), bar("10:45", 651, 653, 651, 652.9)]
    st, ev = O.step(bars, CTX, {"day": "d"})
    assert ev == []


def test_stop_when_price_trades_through_the_other_side():
    bars = RANGE + [bar("09:45", 651, 652.5, 651, 652.4), bar("09:50", 652.4, 652.5, 649.4, 650)]
    st, ev = O.step(bars, CTX, {"day": "d"})
    assert [e["reason"] for e in ev if e["kind"] == "exit"] == ["STOP"] and st["closed"]


def test_half_at_1_5r_then_ema9_trail_and_incremental_calls_do_not_repeat():
    # risk = 652.4 - 649.5 = 2.9 -> 1.5R = 4.35 -> needs a high of 656.75
    path = RANGE + [bar("09:45", 651, 652.5, 651, 652.4), bar("09:50", 652.4, 657, 652.3, 656.5),
                    bar("09:55", 656.5, 656.6, 651.0, 651.2)]
    st, ev = O.step(path, CTX, {"day": "d"})
    assert [e["reason"] for e in ev if e["kind"] == "exit"] == ["HALF_1.5R", "EMA9_TRAIL"]
    st2, ev2 = O.step(path, CTX, st)               # same bars again: nothing new
    assert ev2 == []


def test_daily_context_and_never_raises(tmp_path, monkeypatch):
    days = [{"high": 100 + i, "low": 96 + i, "close": 98 + i} for i in range(20)]
    c = O.daily_context(days)
    assert c["prior_range"] == 4.0 and c["atr14"] > 0
    assert O.daily_context(days[:5]) is None and O.daily_context([{"x": 1}] * 20) is None
    monkeypatch.setattr(O, "STATE_PATH", str(tmp_path / "no" / "dir" / "s.json"))
    monkeypatch.setattr(O, "_bars_today", lambda now: (_ for _ in ()).throw(RuntimeError("feed down")))
    from datetime import datetime
    O.observe(datetime(2026, 12, 10, 10, 0, tzinfo=O.NY))     # swallowed
    monkeypatch.setattr(O, "ENABLED", False)
    O.observe()


def test_candidate_d_cuts_on_an_ema9_close_while_the_baseline_keeps_holding():
    # entry 652.4 (stop 649.5). A dip that closes under the 9-EMA but stays above the stop: D exits, baseline holds.
    path = RANGE + [bar("09:45", 651, 652.5, 651, 652.4), bar("09:50", 652.4, 652.6, 650.7, 650.8)]
    st, ev = O.step(path, CTX, {"day": "d"})
    assert [e["reason"] for e in ev if e["kind"] == "exit_D"] == ["EMA9_CUT"] and st["d_closed"]
    assert not [e for e in ev if e["kind"] == "exit"] and not st.get("closed")


def test_candidate_d_and_baseline_both_stop_on_the_structural_level():
    path = RANGE + [bar("09:45", 651, 652.5, 651, 652.4), bar("09:50", 652.4, 652.5, 649.4, 650)]
    st, ev = O.step(path, CTX, {"day": "d"})
    assert [e["reason"] for e in ev if e["kind"] == "exit_D"] == ["STOP"]
    assert [e["reason"] for e in ev if e["kind"] == "exit"] == ["STOP"]
