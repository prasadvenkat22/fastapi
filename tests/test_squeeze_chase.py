"""A squeeze entry may pay a few cents above the ask; nothing else changes."""
from trading_engine import squeeze_live, tradier_orders as T


def _run(monkeypatch, chase, is_credit=False, opening=True):
    sent = []
    monkeypatch.setattr(T, "MID_BUDGET_SECONDS", 25.0)
    monkeypatch.setattr(T, "MID_ENTRY_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(T, "MID_ENTRY_MAX_STEPS", 3)
    monkeypatch.setattr(T, "MID_STEP", 0.02)
    monkeypatch.setattr(T, "submit_vertical", lambda *a: sent.append(a[7]) or {"id": "1", "status": "ok"})
    monkeypatch.setattr(T, "order_status", lambda oid: {"status": "open"})
    monkeypatch.setattr(T, "cancel_order", lambda oid: None)
    now = [0.0]
    out = T.work_vertical("QQQ", "2026-12-28", "put", 682.0, 680.0, 1, opening, 0.52, 0.53, is_credit,
                          False, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0], chase=chase)
    return sent, out


def test_without_chase_the_ladder_stops_at_the_ask(monkeypatch):
    sent, out = _run(monkeypatch, 0.0)
    assert sent == [0.52, 0.53] and out["reason"] == "not_filled_at_mid"


def test_chase_sends_the_mid_then_above_the_ask_within_the_time_limit(monkeypatch):
    sent, _ = _run(monkeypatch, 0.03)
    assert sent == [0.52, 0.56]


def test_only_the_squeeze_gets_it_and_it_is_capped(monkeypatch):
    monkeypatch.setenv("TRADING_SQUEEZE_ENTRY_EXTRA", "0.03")
    assert squeeze_live.entry_extra("SQUEEZE:COIL5") == 0.03
    assert squeeze_live.entry_extra("PULLBACK9:VWAP_SMA") == 0.0
    monkeypatch.setenv("TRADING_SQUEEZE_ENTRY_EXTRA", "5")
    assert squeeze_live.entry_extra("SQUEEZE:COIL5") == 0.10
