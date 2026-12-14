from datetime import time as dtime

from trading_engine import pdhl_preview as P
from scripts import pdhl_scorecard as SC

PRIOR = {"high": 650.0, "low": 644.0}


def bar(hhmm, close):
    return {"time": f"2026-12-14T{hhmm}:00", "open": close, "high": close + .1, "low": close - .1, "close": close, "volume": 1000}


def test_signal_call_put_none_and_once_a_day():
    st = {}
    bars = [bar("09:30", 649), bar("09:35", 648)]
    assert P.signal_for(bars, PRIOR, st) is None
    bars.append(bar("09:40", 650.5))                                             # bars arrive one at a time
    s = P.signal_for(bars, PRIOR, st)
    assert s["call"] is True and s["spot"] == 650.5
    bars.append(bar("09:45", 643))
    assert P.signal_for(bars, PRIOR, st) is None                                 # once a day
    st2 = {}
    assert P.signal_for([bar("09:40", 643.5)], PRIOR, st2)["call"] is False


def test_entry_window_and_missing_prior():
    assert P.signal_for([bar("09:30", 651)], PRIOR, {}) is None                  # closes 09:35, before 09:45
    assert P.signal_for([bar("14:00", 651)], PRIOR, {}) is None                  # closes 14:05, after the window
    assert P.signal_for([bar("13:55", 651)], PRIOR, {}) is not None
    assert P.signal_for([bar("10:00", 651)], None, {}) is None


def test_exit_rules():
    assert P.exit_check(1.00, 0.64, 0.66, dtime(11, 0)) == ("STOP", 0.64)
    assert P.exit_check(1.00, 1.38, 1.41, dtime(11, 0)) == ("TP", 1.40)
    assert P.exit_check(1.00, 1.00, 1.02, dtime(15, 45)) == ("FORCE", 1.00)
    assert P.exit_check(1.00, 1.00, 1.02, dtime(11, 0)) is None
    assert P.exit_check(1.00, None, None, dtime(15, 50)) is None                 # no quote, no decision


def test_scorecard_counts_no_signal_days_and_verdicts():
    rows = [{"kind": "session", "day": f"d{i}"} for i in range(30)]
    rows += [{"kind": "exit", "day": "d0", "entry": 1.0, "per_share": 0.5, "chosen": True},
             {"kind": "exit", "day": "d0", "entry": 1.0, "per_share": -0.3, "chosen": False}]
    s = SC.score(rows)
    assert s["sessions"] == 30 and s["signals"] == 1
    assert abs(s["chosen_per_session"] - (50 - 0.46) / 30) < 1e-6
    assert SC.verdict(SC.score(rows[:10])).startswith("KEEP COLLECTING")
    assert SC.verdict(s).startswith("KEEP COLLECTING")                           # positive but below +$3/session


def test_off_switch_and_no_exceptions(monkeypatch):
    monkeypatch.setattr(P, "ENABLED", False)
    assert P.observe() is None


def test_inside_day_tag_is_logged_not_applied():
    days = [{"high": 100 + i, "low": 96 + i, "close": 98 + i} for i in range(10)]          # range 4, ATR ~4
    days.append({"high": 110.0, "low": 109.0, "close": 109.5})                              # range 1 < 0.6 x ATR
    c = P.compression(days)
    assert c["inside_day"] is True and c["range"] == 1.0 and c["atr10"] > 3
    days[-1] = {"high": 113.0, "low": 108.0, "close": 112.0}
    assert P.compression(days)["inside_day"] is False
    assert P.compression(days[:5])["inside_day"] is None                                    # under 11 days: unknown, not False
    prior = {"high": 650.0, "low": 644.0, **P.compression([{"high": 1, "low": 1, "close": 1}])}
    s = P.signal_for([bar("09:40", 650.5)], prior, {})
    assert s is not None and s["inside_day"] is None                                        # a signal still fires either way


def test_scorecard_split_is_information_only():
    rows = [{"kind": "exit", "day": "a", "entry": 1.0, "per_share": 0.4, "chosen": True, "inside_day": True},
            {"kind": "exit", "day": "a", "entry": 1.0, "per_share": -0.2, "chosen": False, "inside_day": True},
            {"kind": "exit", "day": "b", "entry": 1.0, "per_share": -0.3, "chosen": True, "inside_day": False},
            {"kind": "exit", "day": "c", "entry": 1.0, "per_share": 0.1, "chosen": True}]          # untagged: left out
    sp = SC.split_inside(rows)
    assert sp["inside"]["n"] == 1 and sp["other days"]["n"] == 1
    assert sp["inside"]["chosen"] > 39 and sp["other days"]["chosen"] < -30
