"""ORB optional entry gates: net-rising VWAP over N bars and ADDQ moving with the trade. Pure, no network."""
from datetime import datetime, timedelta

from trading_engine import orb_preview as O


def _bars(closes, start="2026-12-21 09:30:00"):
    t0 = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
    out = []
    for i, c in enumerate(closes):
        out.append({"time": (t0 + timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%S"),
                    "open": c, "high": c + 0.1, "low": c - 0.1, "close": c, "volume": 1000})
    return out


def _run(closes, monkeypatch, vbars=0, abars=0, addq=None):
    monkeypatch.setattr(O, "VWAP_SLOPE_BARS", vbars)
    monkeypatch.setattr(O, "ADDQ_BARS", abars)
    monkeypatch.setattr(O, "ENTRY_END", datetime.strptime("12:00", "%H:%M").time())
    return O.step(_bars(closes), None, {"day": "2026-12-21"}, addq)


# flat opening range ~100, then a rise: the breakout bar is index 10 (09:30 + 50 min)
RISING = [100.0] * 3 + [100.2, 100.4, 100.6, 100.8, 101.0, 101.2, 101.4, 101.6, 101.8]
FLAT_THEN_SPIKE = [100.0] * 11 + [101.5]


def test_gates_off_by_default_signals_on_first_breakout(monkeypatch):
    st, ev = _run(RISING, monkeypatch)
    assert st.get("signalled") and ev[0]["kind"] == "signal" and ev[0]["side"] == "CALL"


def test_vwap_slope_blocks_a_spike_after_a_flat_vwap(monkeypatch):
    monkeypatch.setattr(O, "VWAP_SLOPE_MIN", 0.30)
    st, ev = _run(FLAT_THEN_SPIKE, monkeypatch, vbars=6)
    assert not st.get("signalled")                      # VWAP moved ~$0.12 over 6 bars, under the $0.30 minimum


def test_vwap_slope_allows_a_steady_rise(monkeypatch):
    st, ev = _run(RISING, monkeypatch, vbars=6)
    assert st.get("signalled") and ev[0]["vwap_slope"] > 0


def test_addq_missing_blocks(monkeypatch):
    st, _ = _run(RISING, monkeypatch, abars=3, addq=None)
    assert not st.get("signalled")
    st, _ = _run(RISING, monkeypatch, abars=3, addq=lambda dt: None)
    assert not st.get("signalled")


def test_addq_must_move_with_the_trade(monkeypatch):
    base = datetime.strptime("2026-12-21 09:30", "%Y-%m-%d %H:%M")
    rising = lambda dt: (dt - base).total_seconds() / 3000.0       # breadth improving
    falling = lambda dt: -(dt - base).total_seconds() / 3000.0
    st, ev = _run(RISING, monkeypatch, abars=3, addq=rising)
    assert st.get("signalled") and ev[0]["addq_change"] > 0
    st, _ = _run(RISING, monkeypatch, abars=3, addq=falling)
    assert not st.get("signalled")                                  # call, but breadth falling


def test_filter_b_can_be_switched_off(monkeypatch):
    from trading_engine import orb_live as L
    now = datetime(2026, 12, 21, 10, 40)
    prev = {"day": "2026-12-21", "signal": {"call": True, "stop": 99.0, "entry_spot": 101.0, "bar": "2026-12-21T10:35:00"},
            "ctx": {"prior_range": 18.0, "atr10": 15.0}}                    # a wide prior day: filter B refuses it
    monkeypatch.delenv("TRADING_ORB_FILTER_B", raising=False)
    assert L.candidate(now, enabled=True, preview_state=prev, live_state={}) is None
    monkeypatch.setenv("TRADING_ORB_FILTER_B", "false")
    assert L.candidate(now, enabled=True, preview_state=prev, live_state={})["call"] is True


def test_ema9_cut_can_be_switched_off(monkeypatch):
    from trading_engine import orb_live as L
    monkeypatch.delenv("TRADING_ORB_EMA9_CUT", raising=False)
    assert L.ema9_cut_on() is True
    monkeypatch.setenv("TRADING_ORB_EMA9_CUT", "false")
    assert L.ema9_cut_on() is False


def test_orb_exit_skips_the_ema_cut_when_off(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from trading_engine import nodes as N, orb_live as L
    monkeypatch.setattr(L, "load_state", lambda day: {})          # no structural stop level in play
    pos = SimpleNamespace(strategy=N.BULL_CALL_SPREAD)
    band = {"spot": 650.0, "last_close": 649.0, "ema9": 650.5}     # a 1-minute close under the 9-EMA: a call would be cut
    monkeypatch.delenv("TRADING_ORB_EMA9_CUT", raising=False)
    assert N._orb_exit(pos, band, 5.0) == "ORB_EMA9_CUT"
    monkeypatch.setenv("TRADING_ORB_EMA9_CUT", "false")
    assert N._orb_exit(pos, band, 5.0) is None


def _cand(call, pc, sma, monkeypatch, on=True):
    from trading_engine import orb_live as L
    monkeypatch.setenv("TRADING_ORB_TREND_FILTER", "true" if on else "false")
    monkeypatch.setenv("TRADING_ORB_FILTER_B", "false")
    st = {"day": "2026-12-22", "signal": {"call": call, "stop": 99.0, "entry_spot": 101.0, "bar": "2026-12-22T10:35:00"},
          "ctx": {"prior_range": 5.0, "atr10": 9.0, "prior_close": pc, "sma10_close": sma}}
    return L.candidate(datetime(2026, 12, 22, 10, 40), enabled=True, preview_state=st, live_state={})


def test_trend_filter_blocks_a_put_in_an_uptrend_and_a_call_in_a_downtrend(monkeypatch):
    assert _cand(False, 668.0, 650.0, monkeypatch) is None          # put, prior close above its 10-day average
    assert _cand(True, 668.0, 650.0, monkeypatch)["call"] is True   # call with the trend
    assert _cand(True, 640.0, 650.0, monkeypatch) is None           # call in a downtrend
    assert _cand(False, 640.0, 650.0, monkeypatch)["call"] is False


def test_trend_filter_fails_closed_without_daily_data_and_is_off_by_default(monkeypatch):
    assert _cand(True, None, None, monkeypatch) is None
    assert _cand(False, 668.0, 650.0, monkeypatch, on=False) is not None


def test_daily_context_carries_the_trend_inputs():
    days = [{"high": 100 + i, "low": 98 + i, "close": 99 + i} for i in range(20)]
    c = O.daily_context(days)
    assert c["prior_close"] == 118 and abs(c["sma10_close"] - sum(range(109, 119)) / 10) < 1e-9


def test_addq_level_needs_positive_breadth_for_a_call_even_when_it_is_rising(monkeypatch):
    monkeypatch.setattr(O, "ADDQ_LEVEL", True)
    st, ev = _run(RISING, monkeypatch, addq=lambda dt: 0.05)
    assert st.get("signalled") and ev[0]["side"] == "CALL" and ev[0]["addq_level"] > 0
    for level in (-0.05, 0.0, None):
        st, _ = _run(RISING, monkeypatch, addq=lambda dt: level)
        assert not st.get("signalled")


def test_addq_level_needs_negative_breadth_for_a_put(monkeypatch):
    monkeypatch.setattr(O, "ADDQ_LEVEL", True)
    falling = [200.0 - c for c in RISING]
    st, _ = _run(falling, monkeypatch, addq=lambda dt: 0.05)        # yesterday's case: put while breadth is positive
    assert not st.get("signalled")
    st, ev = _run(falling, monkeypatch, addq=lambda dt: -0.05)
    assert st.get("signalled") and ev[0]["side"] == "PUT"
