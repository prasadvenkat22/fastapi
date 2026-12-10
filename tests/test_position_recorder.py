"""The position-path and booked-trade recorders only write logs and never raise."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from trading_engine import position_recorder as PR


def _row(**kw):
    base = dict(strategy="BULL_CALL_SPREAD", playbook="BAND_TOUCH", long_strike=650.0, short_strike=652.0,
                quantity=1, entry_net_debit=0.90, peak_return_pct=12.0,
                opened_at=datetime.now(timezone.utc) - timedelta(minutes=10))
    base.update(kw)
    return SimpleNamespace(**base)


def _lines(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_position_row_has_the_real_book_and_the_mark(tmp_path, monkeypatch):
    f = tmp_path / "positions.jsonl"
    monkeypatch.setattr(PR, "POSITIONS_PATH", str(f))
    PR.record_position(_row(), 650.11, {"bid": 0.84, "ask": 0.90, "mid": 0.87}, 0.87, -3.33, 12.0)
    r = _lines(f)[0]
    assert r["quote"] == {"bid": 0.84, "ask": 0.9, "mid": 0.87}
    assert r["mark"] == 0.87 and r["return_pct"] == -3.33 and r["long"] == 650.0
    assert 9.5 < r["held_min"] < 10.5


def test_open_and_close_rows_show_slippage(tmp_path, monkeypatch):
    f = tmp_path / "trades.jsonl"
    monkeypatch.setattr(PR, "TRADES_PATH", str(f))
    PR.record_open(_row(), 0.88, 0.90, True)
    PR.record_close(_row(), "STOP_LOSS", 0.60, {"bid": 0.58, "ask": 0.62, "mid": 0.60}, 0.57, True,
                    -33.3, 12.0, -33.0)
    o, c = _lines(f)
    assert o["kind"] == "open" and o["slippage"] == 0.02
    assert c["kind"] == "close" and c["reason"] == "STOP_LOSS"
    assert c["fill_vs_bid"] == -0.01 and c["fill_vs_mark"] == -0.03 and c["realized_dollars"] == -33.0


def test_missing_quote_is_recorded_as_null(tmp_path, monkeypatch):
    f = tmp_path / "trades.jsonl"
    monkeypatch.setattr(PR, "TRADES_PATH", str(f))
    PR.record_close(_row(), "FORCE_CLOSE", 0.5, None, 0.45, True, -44.0, 0.0, -45.0, rejected=False)
    c = _lines(f)[0]
    assert c["quote"]["bid"] is None and c["fill_vs_bid"] is None


def test_never_raises_and_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(PR, "POSITIONS_PATH", str(tmp_path / "no" / "such" / "dir" / "p.jsonl"))
    PR.record_position(_row(), 650.0, None, 0.9, 0.0, 0.0)       # unwritable path: swallowed
    PR.record_position(None, 650.0, None, 0.9, 0.0, 0.0)
    f = tmp_path / "t.jsonl"
    monkeypatch.setattr(PR, "TRADES_PATH", str(f))
    monkeypatch.setattr(PR, "ENABLED", False)
    PR.record_open(_row(), 0.9, 0.9, True)
    assert not f.exists()
