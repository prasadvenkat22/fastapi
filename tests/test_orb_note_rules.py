"""The pasted-note ORB entry filters and exits: all off by default."""
from datetime import datetime, timedelta

from trading_engine import orb_live as L, orb_preview as P


def _bar(minute: int, close: float, volume: float = 100.0) -> dict:
    t = datetime(2026, 12, 22, 9, 30) + timedelta(minutes=minute)
    return {"time": t.strftime("%Y-%m-%dT%H:%M:%S"), "open": close, "high": close + 0.2, "low": close - 0.2,
            "close": close, "volume": volume}


def _signal(monkeypatch, close=101.0, volume=100.0, atr=10.0, **settings):
    for name in ("VWAP_SLOPE_BARS", "ADDQ_BARS"):
        monkeypatch.setattr(P, name, 0)
    monkeypatch.setattr(P, "ADDQ_LEVEL", False)
    for name, value in {"BREAK_BUFFER": 0.0, "REQUIRE_EMA9": False, "VOLUME_MULT": 0.0, "MAX_WIDTH_ATR": 0.0, **settings}.items():
        monkeypatch.setattr(P, name, value)
    bars = [_bar(0, 100.0), _bar(5, 100.0), _bar(10, 100.0), _bar(15, close, volume)]
    state, _ = P.step(bars, {"atr14": atr, "atr10": atr, "prior_range": 1.0}, {})
    return state.get("signal")


def test_entry_filters(monkeypatch):
    assert _signal(monkeypatch) is not None
    assert _signal(monkeypatch, close=100.25, BREAK_BUFFER=0.10) is None      # range high is 100.2
    assert _signal(monkeypatch, close=100.35, BREAK_BUFFER=0.10) is not None
    assert _signal(monkeypatch, REQUIRE_EMA9=True) is not None
    assert _signal(monkeypatch, volume=110.0, VOLUME_MULT=1.2) is None
    assert _signal(monkeypatch, volume=130.0, VOLUME_MULT=1.2) is not None
    assert _signal(monkeypatch, atr=0.5, MAX_WIDTH_ATR=0.4) is None           # range 0.4 > 0.2
    assert _signal(monkeypatch, atr=10.0, MAX_WIDTH_ATR=0.4) is not None


def test_exits(monkeypatch):
    now = datetime(2026, 12, 22, 10, 30)
    live = {"opened": "2026-12-22T10:00:00", "bar": "2026-12-22T09:55:00", "call": True}
    pv = {"orh": 102.0, "orl": 100.0}

    def exit_(ret, peak=None, playbook=L.PLAYBOOK, close=101.5):
        return L.note_exit(playbook, ret, peak, now, live_state=live, preview_state=pv, bars=[_bar(55, close)])

    for name in ("TAKE_PROFIT_PCT", "BREAKEVEN_ARM_PCT", "TIME_STOP_MIN", "MIDPOINT_STOP"):
        monkeypatch.delenv("TRADING_ORB_" + name, raising=False)
    assert exit_(90.0, close=99.0) is None
    monkeypatch.setenv("TRADING_ORB_TAKE_PROFIT_PCT", "40")
    assert exit_(41.0) == "ORB_TAKE_PROFIT"
    assert exit_(41.0, playbook="PULLBACK9:VWAP_SMA") is None
    monkeypatch.setenv("TRADING_ORB_BREAKEVEN_ARM_PCT", "25")
    assert exit_(0.0, peak=30.0) == "ORB_BREAKEVEN"
    monkeypatch.setenv("TRADING_ORB_TIME_STOP_MIN", "20")
    assert exit_(5.0, peak=10.0) == "ORB_TIME_STOP"
    assert exit_(5.0, peak=30.0) is None                                      # reached the gain: no time stop
    monkeypatch.setenv("TRADING_ORB_MIDPOINT_STOP", "true")
    assert exit_(5.0, peak=30.0, close=100.9) == "ORB_MIDPOINT"
    assert exit_(5.0, peak=30.0, close=101.5) is None
