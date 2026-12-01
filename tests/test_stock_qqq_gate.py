"""Single-stock 0DTE uses the QQQ engine's entry rules."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from trading_engine import stock_qqq_gate as g

NY = ZoneInfo("America/New_York")


def _series(start, step, n=40):
    # accelerating, so the EMA9-to-SMA20 gap keeps widening (a straight line has a constant gap)
    return pd.Series([start + step * i + step * i * i / 40 for i in range(n)])


def test_regime_follows_the_trend_and_needs_enough_bars():
    assert g.regime(_series(100, 0.1)) == "CALL"
    assert g.regime(_series(100, -0.1)) == "PUT"
    assert g.regime(_series(100, 0.1, n=10)) is None


def test_addq_rules_match_the_qqq_engine(monkeypatch):
    monkeypatch.setenv("TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES", "30")
    monkeypatch.setenv("TRADING_BAND_TOUCH_ADDQ_ENTRY_MIN", "0.1")
    assert g.addq_refusal(False, 0.13, 0.20)        # Dec 1 put: breadth positive
    assert g.addq_refusal(False, -0.01, 0.05)       # Dec 1 put: breadth flat
    assert g.addq_refusal(False, -0.2, -0.1) is None
    assert g.addq_refusal(True, 0.2, 0.1) is None
    assert g.addq_refusal(True, 0.2, None)          # direction unknown refuses
    assert g.addq_refusal(True, None, None) is None  # no reading never blocks


def test_chasing_and_put_cutoff(monkeypatch):
    monkeypatch.setenv("TRADING_BAND_TOUCH_EXTREME_PCT", "10")
    assert g.extreme_refusal(True, 109.9, 110, 100)
    assert g.extreme_refusal(False, 100.5, 110, 100)
    assert g.extreme_refusal(True, 105, 110, 100) is None
    assert g.extreme_refusal(True, 100.2, 100.3, 100.0) is None     # range too small to read
    monkeypatch.setenv("TRADING_BAND_TOUCH_PUT_END", "14:00")
    assert g.put_cutoff_refusal(False, datetime(2026, 12, 1, 14, 1, tzinfo=NY))
    assert g.put_cutoff_refusal(False, datetime(2026, 12, 1, 13, 59, tzinfo=NY)) is None
    assert g.put_cutoff_refusal(True, datetime(2026, 12, 1, 15, 0, tzinfo=NY)) is None


def test_mode_defaults_to_veto(monkeypatch):
    monkeypatch.delenv("TRADING_DTE0_QQQ_GATE", raising=False)
    assert g.mode() == "veto"
    monkeypatch.setenv("TRADING_DTE0_QQQ_GATE", "false")
    assert g.mode() == "off"
