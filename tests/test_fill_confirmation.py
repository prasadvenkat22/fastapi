"""An ordinary order the broker filled must be recorded as filled."""
from trading_engine import service, tradier_orders


def _live(monkeypatch, order):
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(tradier_orders, "order_status", lambda _id: order)


def test_filled_close_is_marked_with_the_fill_price(monkeypatch):
    _live(monkeypatch, {"status": "filled", "avg_fill_price": -0.84})
    result = {"id": 1, "status": "ok"}
    assert service._close_rejected(result) is False
    assert result["filled"] is True and result["fill_price"] == 0.84


def test_mid_worked_fill_is_left_as_recorded(monkeypatch):
    _live(monkeypatch, {"status": "filled", "avg_fill_price": 0.50})
    result = {"id": 1, "status": "ok", "filled": True, "fill_price": 0.89}
    assert service._close_rejected(result) is False
    assert result["fill_price"] == 0.89


def test_rejected_order_is_not_marked(monkeypatch):
    _live(monkeypatch, {"status": "rejected"})
    result = {"id": 1, "status": "ok"}
    assert service._close_rejected(result) is True
    assert "filled" not in result
