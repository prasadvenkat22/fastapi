"""The live squeeze model: switch, limits, exits and the 1-contract entry."""
from datetime import datetime
from types import SimpleNamespace

from trading_engine import nodes, orb_live, squeeze_live as L, squeeze_preview as S, tradier_orders
from trading_engine.broker import MockBrokerClient

BARS = [{"time": "2026-12-23T10:55:00"}]
NOW = datetime(2026, 12, 23, 11, 1)


def test_candidate_guards(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(S, "signal", lambda bars: False)
    monkeypatch.delenv("TRADING_SQUEEZE_LIVE", raising=False)
    assert L.candidate(NOW, BARS, []) is None                                  # off by default
    monkeypatch.setenv("TRADING_SQUEEZE_LIVE", "true")
    assert L.candidate(NOW, BARS, [])["call"] is False
    assert L.candidate(datetime(2026, 12, 23, 11, 30), BARS, []) is None       # stale bar
    assert L.candidate(NOW, BARS, [{"realized_dollars": -20}] * 2) is None     # two losses
    L.mark_tried("2026-12-23", BARS[0]["time"])
    assert L.candidate(NOW, BARS, []) is None                                  # one order per signal


def test_exits():
    assert L.exit_reason(L.PLAYBOOK, 101.0, 101.0) == "SQUEEZE_TARGET"
    assert L.exit_reason(L.PLAYBOOK, 0.0, 30.0) == "SQUEEZE_BREAKEVEN"
    assert L.exit_reason(L.PLAYBOOK, -10.0, 10.0) is None
    assert L.exit_reason("PULLBACK9:VWAP_SMA", 150.0, 150.0) is None
    assert orb_live.is_orb_position(L.PLAYBOOK) and L.stop_pct() == -40.0


def test_entry_buys_one_contract(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_SQUEEZE_LIVE", "true")
    monkeypatch.setattr(L, "STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(L, "candidate", lambda now: {"call": True, "bar": "b", "day": "d"})
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(nodes, "current_equity", lambda budget: SimpleNamespace(halted=False))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: 668.2)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda: None)
    monkeypatch.setattr(nodes, "chain_vertical", lambda *a: {"ask": 0.75})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, per: q)
    broker = MockBrokerClient(position=None, available_cash=500)
    assert nodes._squeeze_entry(broker, NOW, False, False) == ("BUY_CALL_SPREAD", L.PLAYBOOK)
    pos = broker.get_open_position()
    assert (pos.quantity, pos.long_strike, pos.short_strike) == (1, 668.0, 670.0)
    assert nodes._squeeze_entry(broker, NOW, False, False) is None             # already holding


def test_two_trades_a_day_then_no_more(monkeypatch, tmp_path):
    import json
    from trading_engine import position_recorder
    journal = tmp_path / "trades.jsonl"
    monkeypatch.setattr(position_recorder, "TRADES_PATH", str(journal))
    monkeypatch.setattr(L, "STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(S, "signal", lambda bars: True)
    monkeypatch.setenv("TRADING_SQUEEZE_LIVE", "true")
    monkeypatch.delenv("TRADING_SQUEEZE_MAX_TRADES", raising=False)

    def row(kind, **kw):
        return json.dumps({"t": "2026-12-23T16:00:00+00:00", "kind": kind, "playbook": L.PLAYBOOK, **kw}) + "\n"

    journal.write_text(row("open", filled=False) + row("open", filled=True) + row("close", filled=True))
    assert L.candidate(NOW, BARS, []) is not None                  # one filled trade; the unfilled try is free
    with open(journal, "a") as fh:
        fh.write(row("open", filled=True))
    assert L.candidate(NOW, BARS, []) is None
    monkeypatch.setenv("TRADING_SQUEEZE_MAX_TRADES", "0")
    assert L.candidate(NOW, BARS, []) is not None


def test_ratchet_trails_the_peak_once_armed(monkeypatch):
    from trading_engine import squeeze_live as sl
    monkeypatch.setenv("TRADING_SQUEEZE_RATCHET_ARM_PCT", "50")
    monkeypatch.setenv("TRADING_SQUEEZE_RATCHET_GIVEBACK_PCT", "20")
    assert sl.exit_reason(sl.PLAYBOOK, 71, 90) is None
    assert sl.exit_reason(sl.PLAYBOOK, 70, 90) == "SQUEEZE_RATCHET"
    assert sl.exit_reason(sl.PLAYBOOK, 0, 90) == "SQUEEZE_RATCHET"       # a gap straight back still sells
    assert sl.exit_reason(sl.PLAYBOOK, 20, 49) is None                   # not armed
    assert sl.exit_reason(sl.PLAYBOOK, 100, 100) == "SQUEEZE_TARGET"
    assert sl.exit_reason("PULLBACK9:TREND", 10, 90) is None


def test_ratchet_is_off_by_default(monkeypatch):
    from trading_engine import squeeze_live as sl
    monkeypatch.delenv("TRADING_SQUEEZE_RATCHET_ARM_PCT", raising=False)
    assert sl.exit_reason(sl.PLAYBOOK, 40, 90) is None


def test_second_trade_only_after_a_win(monkeypatch, tmp_path):
    monkeypatch.setattr(L, "STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(S, "signal", lambda bars: True)
    monkeypatch.setattr(L.pullback9, "trades_taken", lambda day, playbook: 1)
    monkeypatch.setenv("TRADING_SQUEEZE_LIVE", "true")
    monkeypatch.setenv("TRADING_WIN_TO_CONTINUE", "true")
    monkeypatch.setenv("TRADING_SQUEEZE_MAX_TRADES", "4")
    assert L.candidate(NOW, BARS, [{"realized_dollars": -20}]) is None
    assert L.candidate(NOW, BARS, [{"realized_dollars": 0}]) is None
    assert L.candidate(NOW, BARS, [{"realized_dollars": 20}]) is not None
