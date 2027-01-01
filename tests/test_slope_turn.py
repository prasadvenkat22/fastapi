"""SMA slope turn entries: band touch, then the SMA turns back."""
import pandas as pd
import pytest

from trading_engine import nodes


def _bars(closes, lows=None, highs=None, start="2026-12-29 10:00"):
    idx = pd.date_range(start, periods=len(closes), freq="1min", tz="America/New_York")
    return pd.DataFrame({"Close": closes, "Low": lows or closes, "High": highs or closes}, index=idx)


def _v_shape():
    """Flat, a slide that reaches the lower band, then a recovery that turns the 20-SMA up."""
    closes = [750.0 + (0.1 if i % 2 else -0.1) for i in range(30)]
    closes += [749.0, 748.6, 748.2, 747.8] + [748.0 + 0.4 * i for i in range(20)]
    return closes


def _first_signal(closes, **k):
    for n in range(12, len(closes) + 1):
        side = nodes.slope_turn(_bars(closes[:n], **k))
        if side:
            return n, side
    return None, None


def test_call_after_a_lower_touch_once_the_sma_turns(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_WAIT", 30)
    n, side = _first_signal(_v_shape())
    assert side == "LOWER" and n > 34          # after the slide, not during it


def test_put_is_the_mirror(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_WAIT", 30)
    assert _first_signal([1500.0 - c for c in _v_shape()])[1] == "UPPER"


def test_a_touch_older_than_the_wait_is_ignored(monkeypatch):
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_WAIT", 1)
    assert _first_signal(_v_shape()) == (None, None)


def test_entry_touch_uses_the_slope_signal_only_in_slope_mode(monkeypatch):
    tb = {"slope_signal": "UPPER", "touch": "LOWER", "ema_signal": "CALL"}
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_MODE", True)
    assert nodes.entry_touch(tb) == "UPPER"
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_MODE", False)
    monkeypatch.setattr(nodes, "BAND_TOUCH_EMA_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_CALLS_ON_FADE", False)
    assert nodes.entry_touch(tb) == "LOWER"


def test_refusals_addq_and_the_trade_chain(monkeypatch):
    from datetime import datetime
    now = datetime(2026, 12, 29, 11, 0, tzinfo=nodes.NY)
    closes, taken = [], [0]
    monkeypatch.setattr(nodes.pullback9, "_closes", lambda *a: closes)
    monkeypatch.setattr(nodes.pullback9, "trades_taken", lambda *a: taken[0])
    up = {"breadth_net_ratio": 0.3, "breadth_ratio_ago": 0.1}
    assert nodes.slope_refusal(True, up, now) is None
    assert "not down" in nodes.slope_refusal(False, up, now)
    assert "unknown" in nodes.slope_refusal(True, {"breadth_net_ratio": 0.3}, now)
    assert "session" in nodes.slope_refusal(True, up, now.replace(hour=15, minute=30))
    closes[:] = [{"realized_dollars": -5}]
    taken[0] = 1
    assert nodes.slope_refusal(True, up, now) is None               # the second trade is free
    closes[:] = [{"realized_dollars": 10}]
    assert nodes.slope_refusal(True, up, now) is None               # and after a winning first
    closes[:] = [{"realized_dollars": 10}, {"realized_dollars": -5}]
    taken[0] = 2
    assert "not unlocked" in nodes.slope_refusal(True, up, now)
    closes[:] = [{"realized_dollars": 10}] * 4
    taken[0] = 4
    assert "cap 4" in nodes.slope_refusal(True, up, now)


@pytest.mark.parametrize("size, equity, limit", [(1, 6500.0, 390.0), (2, 530.0, 0.0)])   # 2nd: the server's caps
def test_an_entry_is_the_set_number_of_contracts(monkeypatch, size, equity, limit):
    from trading_engine.broker import MockBrokerClient
    monkeypatch.setenv("TRADING_BUCKET_QQQ_0DTE", "true")
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_MODE", True)
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_CONTRACTS", size)
    monkeypatch.setattr(nodes, "MIN_ONE_CONTRACT", True)
    monkeypatch.setattr(nodes, "POSITION_BUDGET", 6500.0)
    monkeypatch.setattr(nodes, "_band_touch", lambda: {"slope_signal": "LOWER", "spot": 700.2, "mid": 700.0,
                                                        "upper": 701.0, "lower": 699.0, "touch": None})
    monkeypatch.setattr(nodes, "slope_refusal", lambda *a: None)
    monkeypatch.setattr(nodes, "is_past_force_close", lambda *a, **k: False)
    monkeypatch.setattr(nodes, "_is_within_opening_warmup", lambda: False)
    for name in ("win_pause_active", "entry_cap_reached", "midday_pause_active"):
        monkeypatch.setattr(nodes, name, lambda: False)
    monkeypatch.setattr(nodes, "blocked_direction", lambda: None)
    monkeypatch.setattr(nodes, "consecutive_losses_today", lambda: 0)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda: {})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, cost: q)
    monkeypatch.setattr(nodes, "log_price_divergence", lambda *a: None)
    monkeypatch.setattr(nodes, "window_for", lambda *a: nodes.PB.window_by_playbook("BAND_TOUCH"))   # any time of day
    from types import SimpleNamespace
    monkeypatch.setattr(nodes, "current_equity", lambda *a: SimpleNamespace(equity=equity, halted=False, daily_loss_limit=limit))
    from trading_engine import quote_recorder
    monkeypatch.setattr(quote_recorder, "record", lambda *a: None)
    monkeypatch.setattr(nodes.tradier_orders, "LIVE_ORDERS", True)          # the server's case: cap of 10
    monkeypatch.setattr(nodes.tradier_orders, "MAX_CONTRACTS", 10)
    monkeypatch.setattr(nodes, "window_for_direction", lambda *a: nodes.PB.window_by_playbook("BAND_TOUCH"))
    broker = MockBrokerClient(position=None, available_cash=6500.0)
    broker.slot = "band"
    out = nodes.execution_risk_agent({}, broker)
    assert out["execution_status"] == "BUY_CALL_SPREAD"
    pos = broker.get_open_position()
    assert pos.quantity == size and pos.playbook == "BAND_TOUCH:TOUCH"


def test_a_band_touch_is_closed_after_the_time_limit(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    monkeypatch.setattr(nodes, "BAND_TOUCH_MAX_HOLD_MINUTES", 40)
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_MODE", True)
    now = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
    pos = lambda mins, pb="BAND_TOUCH:TOUCH": SimpleNamespace(playbook=pb, opened_at=now - timedelta(minutes=mins))
    assert not nodes.band_time_up(pos(39), now)
    assert nodes.band_time_up(pos(40), now)
    assert nodes.band_time_up(SimpleNamespace(playbook="BAND_TOUCH:TOUCH", opened_at=(now - timedelta(minutes=41)).replace(tzinfo=None)), now)
    assert not nodes.band_time_up(pos(90, "PULLBACK9:VWAP_SMA"), now)
    monkeypatch.setattr(nodes, "BAND_TOUCH_MAX_HOLD_MINUTES", 0)
    assert not nodes.band_time_up(pos(90), now)
