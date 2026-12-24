"""The Holding log line names the take profit that applies to that position, not the engine's."""
from trading_engine import nodes


def test_each_model_shows_its_own_target(monkeypatch):
    monkeypatch.setenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "60")
    monkeypatch.setenv("TRADING_ORB_TAKE_PROFIT_PCT", "0")
    assert nodes.shown_take_profit("PULLBACK9:VWAP_SMA", False, 40.0) == 60.0
    assert nodes.shown_take_profit("SQUEEZE:COIL5", False, 40.0) == 100.0
    assert nodes.shown_take_profit("ORB_D:X", False, 40.0) is None
    assert nodes.shown_take_profit("BAND_TOUCH:TOUCH", False, 40.0) == 40.0
    assert nodes.shown_take_profit("BAND_TOUCH:TOUCH", True, 40.0) is None


def test_a_pullback_with_its_target_off_shows_none(monkeypatch):
    monkeypatch.setenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "0")
    assert nodes.shown_take_profit("PULLBACK9:VWAP_SMA", False, 40.0) is None
