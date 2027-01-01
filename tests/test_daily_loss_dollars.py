"""The account-wide daily loss limit in dollars."""
from datetime import datetime

import pytest

from trading_engine import equity


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def query(self, *a):
        return self

    def all(self):
        return self.rows

    def close(self):
        pass


@pytest.mark.parametrize("limit, pnl, halted", [
    (100.0, -99.0, False), (100.0, -100.0, True), (100.0, -130.0, True), (0.0, -500.0, False)])
def test_halts_at_the_dollar_limit(monkeypatch, limit, pnl, halted):
    now = datetime.now(equity.NY)
    monkeypatch.setattr(equity, "SessionLocal", lambda: _Session([(pnl / 2, now), (pnl / 2, now)]))   # two models
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_DOLLARS", limit)
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_PCT", 0.0)
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_FUNDS_PCT", 0.0)
    assert equity.current_equity(230.0).halted is halted


@pytest.mark.parametrize("raw, first_lost_cap", [("1", 1), ("2", 2), ("4", 4), ("junk", 2)])
def test_free_trades_is_a_setting(monkeypatch, raw, first_lost_cap):
    from trading_engine import pullback9
    monkeypatch.setenv("TRADING_PULLBACK9_FREE_TRADES", raw)
    monkeypatch.setenv("TRADING_PULLBACK9_MAX_TRADES", "4")
    monkeypatch.setenv("TRADING_WIN_TO_CONTINUE", "true")
    assert pullback9.daily_cap("d", [{"realized_dollars": -5}]) == first_lost_cap


@pytest.mark.parametrize("from_peak, pnls, halted", [
    (True, [200, 300, 200, -199], False), (True, [200, 300, 200, -200], True), (False, [200, 300, 200, -200], False),
    (True, [-200], True), (True, [-150, 300, -200], True), (True, [-150, 100], False)])
def test_limit_from_the_days_high(monkeypatch, from_peak, pnls, halted):
    now = datetime.now(equity.NY).replace(hour=12, minute=0)
    rows = [(float(p), now.replace(minute=i)) for i, p in enumerate(pnls)]
    monkeypatch.setattr(equity, "SessionLocal", lambda: _Session(rows[::-1]))        # order must not matter
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_DOLLARS", 200.0)
    monkeypatch.setattr(equity, "DAILY_LOSS_FROM_PEAK", from_peak)
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_PCT", 0.0)
    monkeypatch.setattr(equity, "MAX_DAILY_LOSS_FUNDS_PCT", 0.0)
    assert equity.current_equity(230.0).halted is halted
