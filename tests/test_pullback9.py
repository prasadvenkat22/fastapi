"""9-EMA pullback model: trigger, mirror, freshness, and its exits. No network."""
from datetime import datetime, time as dtime, timedelta

from trading_engine import orb_live as L, pullback9 as P

END = dtime(15, 30)


def _session(day, closes, lows=None):
    t0 = datetime.strptime(day + " 09:30", "%Y-%m-%d %H:%M")
    return [{"time": (t0 + timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%S"), "close": c,
             "high": c + 0.05, "low": (lows or {}).get(i, c - 0.05), "volume": 1000} for i, c in enumerate(closes)]


UP = [100 + 0.2 * i for i in range(20)]
BARS = _session("2026-12-21", [99.0] * 30) + _session("2026-12-22", UP, lows={14: 101.8})   # bar 14 (10:40) dips to the EMA


def test_call_on_a_pullback_reclaim_and_none_without_the_pullback():
    s = next(P.signals(BARS, "2026-12-22", END))
    assert s["call"] is True and s["bar"].endswith("10:40:00") and s["stop"] is None
    flat = _session("2026-12-21", [99.0] * 30) + _session("2026-12-22", UP)
    assert next(P.signals(flat, "2026-12-22", END), None) is None


def test_put_is_the_mirror():
    flip = [dict(b, close=200 - b["close"], high=200 - b["low"], low=200 - b["high"]) for b in BARS]
    assert next(P.signals(flip, "2026-12-22", END))["call"] is False


def test_only_a_fresh_signal_is_tradable():
    assert P.candidate(datetime(2026, 12, 22, 10, 46), END, BARS)["call"] is True
    assert P.candidate(datetime(2026, 12, 22, 11, 0), END, BARS) is None          # 15 minutes late
    assert P.candidate(datetime(2026, 12, 22, 10, 46), dtime(10, 40), BARS) is None


def test_it_replaces_orb_and_honours_the_daily_cap(monkeypatch):
    monkeypatch.setattr(P, "_bars", lambda now: BARS)
    monkeypatch.setenv("TRADING_PULLBACK9_LIVE", "true")
    now = datetime(2026, 12, 22, 10, 46)
    assert L.candidate(now, enabled=False, live_state={})["playbook"] == P.PLAYBOOK
    assert L.candidate(now, live_state={"count": 1}) is None                       # default cap is one
    monkeypatch.setenv("TRADING_PULLBACK9_MAX_TRADES", "0")                          # no limit
    assert L.candidate(now, live_state={"count": 9, "bar": "2026-12-22T10:00:00"}) is not None
    assert L.candidate(now, live_state={"count": 1, "bar": "2026-12-22T10:40:00"}) is None   # never the same signal twice
    assert L.is_orb_position(P.PLAYBOOK)


def test_no_structural_or_ema_exit(monkeypatch):
    from types import SimpleNamespace
    from trading_engine import nodes as N
    monkeypatch.setattr(L, "load_state", lambda day: {"stop": 700.0})
    monkeypatch.setenv("TRADING_ORB_EMA9_CUT", "true")
    pos = SimpleNamespace(strategy=N.BULL_CALL_SPREAD, playbook=P.PLAYBOOK)
    assert N._orb_exit(pos, {"spot": 650.0, "last_close": 649.0, "ema9": 650.5}, -5.0) is None


def test_take_profit_only_for_pullback_positions_and_off_by_default(monkeypatch):
    monkeypatch.delenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", raising=False)
    assert not P.take_profit_hit(P.PLAYBOOK, 90.0)
    monkeypatch.setenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "40")
    assert P.take_profit_hit(P.PLAYBOOK, 40.0)
    assert not P.take_profit_hit(P.PLAYBOOK, 39.9)
    assert not P.take_profit_hit("ORB_D:BREAKOUT", 90.0)


def test_contracts_setting(monkeypatch):
    monkeypatch.delenv("TRADING_PULLBACK9_CONTRACTS", raising=False)
    assert P.contracts() == 1
    for raw, want in (("2", 2), ("0", 1), ("-3", 1), ("two", 1)):
        monkeypatch.setenv("TRADING_PULLBACK9_CONTRACTS", raw)
        assert P.contracts() == want


def test_bonus_trades_unlock_only_after_the_first_trades_all_win(monkeypatch):
    monkeypatch.setenv("TRADING_PULLBACK9_MAX_TRADES", "2")
    monkeypatch.delenv("TRADING_PULLBACK9_BONUS_TRADES", raising=False)
    win, loss = {"realized_dollars": 30.0}, {"realized_dollars": -25.0}
    assert P.daily_cap("2026-12-23", [win, win]) == 2                    # off by default
    monkeypatch.setenv("TRADING_PULLBACK9_BONUS_TRADES", "2")
    assert P.daily_cap("2026-12-23", [win, win]) == 4
    assert P.daily_cap("2026-12-23", [win, win, loss]) == 4              # only the first two decide
    for closes in ([], [win], [win, loss], [loss, win], [win, {"realized_dollars": None}]):
        assert P.daily_cap("2026-12-23", closes) == 2


def test_third_trade_on_needs_the_one_before_to_win(monkeypatch):
    monkeypatch.setenv("TRADING_WIN_TO_CONTINUE", "true")
    monkeypatch.setenv("TRADING_PULLBACK9_MAX_TRADES", "4")
    monkeypatch.setenv("TRADING_PULLBACK9_BONUS_TRADES", "2")          # ignored under this rule
    win, loss, flat = {"realized_dollars": 30.0}, {"realized_dollars": -25.0}, {"realized_dollars": 0.0}
    for closes, cap in (([], 2), ([loss], 2), ([win], 2), ([win, loss], 2), ([win, flat], 2), ([loss, win], 3),
                        ([win, win], 3), ([loss, win, loss], 3), ([loss, win, win], 4), ([win, win, win, win], 4)):
        assert P.daily_cap("2026-12-23", closes) == cap, closes


def test_unfilled_tries_are_not_trades(monkeypatch, tmp_path):
    import json
    from trading_engine import position_recorder
    journal = tmp_path / "trades.jsonl"
    monkeypatch.setattr(position_recorder, "TRADES_PATH", str(journal))
    row = {"t": "2026-12-23T16:00:00+00:00", "kind": "open", "playbook": P.PLAYBOOK}
    journal.write_text(json.dumps({**row, "filled": False}) + "\n")
    assert P.trades_taken("2026-12-23") == 0
    journal.write_text(json.dumps({**row, "filled": True}) + "\n")
    assert P.trades_taken("2026-12-23") == 1


def test_pullback_ratchet_trails_the_peak_once_armed(monkeypatch):
    from trading_engine import pullback9 as p
    monkeypatch.setenv("TRADING_PULLBACK9_RATCHET_ARM_PCT", "40")
    monkeypatch.setenv("TRADING_PULLBACK9_RATCHET_GIVEBACK_PCT", "30")
    assert not p.ratchet_hit(p.PLAYBOOK, 55, 26)
    assert p.ratchet_hit(p.PLAYBOOK, 55, 25)
    assert not p.ratchet_hit(p.PLAYBOOK, 39, 2)           # not armed
    assert not p.ratchet_hit("SQUEEZE:COIL5", 55, 0)
    monkeypatch.setenv("TRADING_PULLBACK9_RATCHET_ARM_PCT", "0")
    assert not p.ratchet_hit(p.PLAYBOOK, 55, 0)
