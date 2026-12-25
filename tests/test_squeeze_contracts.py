"""Squeeze size is a setting, and a partly filled 2-lot is recorded as 1."""
from trading_engine import squeeze_live, tradier_orders as T


def test_contracts_setting(monkeypatch):
    monkeypatch.delenv("TRADING_SQUEEZE_CONTRACTS", raising=False)
    assert squeeze_live.contracts() == 1
    monkeypatch.setenv("TRADING_SQUEEZE_CONTRACTS", "2")
    assert squeeze_live.contracts() == 2
    monkeypatch.setenv("TRADING_SQUEEZE_CONTRACTS", "0")
    assert squeeze_live.contracts() == 1


def _filled_qty(monkeypatch, per_leg):
    monkeypatch.setattr(T, "submit_vertical", lambda *a: {"id": "1", "status": "ok"})
    monkeypatch.setattr(T, "order_status", lambda oid: {
        "status": "canceled", "exec_quantity": 2 * per_leg, "avg_fill_price": 0.52,
        "leg": [{"exec_quantity": per_leg}, {"exec_quantity": per_leg}]})
    monkeypatch.setattr(T, "cancel_order", lambda oid: None)
    now = [0.0]
    out = T.work_vertical("QQQ", "2026-12-28", "put", 682.0, 680.0, 2, True, 0.52, 0.53, False, False,
                          sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    return out["filled_qty"]


def test_one_of_two_filled_is_one(monkeypatch):
    assert _filled_qty(monkeypatch, 1) == 1


def test_two_of_two_filled_is_two(monkeypatch):
    assert _filled_qty(monkeypatch, 2) == 2
