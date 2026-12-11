import importlib.util
import os

spec = importlib.util.spec_from_file_location("orb_scorecard", os.path.join(os.path.dirname(__file__), "..", "scripts", "orb_scorecard.py"))
SC = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SC)


def book(bid, ask):
    return {"bid": bid, "ask": ask, "mid": round((bid + ask) / 2, 3)}


def day(d, call_entry, call_exit, b=True, c=True):
    return [
        {"kind": "session", "day": d},
        {"kind": "signal", "day": d, "side": "CALL", "filter_B_prior_lt_atr10": b, "filter_C_width": c,
         "books": {"call": book(*call_entry), "put": book(0.50, 0.54)}},
        {"kind": "exit", "day": d, "reason": "STOP", "leg": 1.0,
         "books": {"call": book(*call_exit), "put": book(0.80, 0.84)}},
    ]


def test_natural_fills_cost_more_than_assumed_and_inverse_is_the_other_option():
    rows = day("d1", (0.88, 0.92), (1.18, 1.22))
    t = SC.trades(rows)[0]
    assumed, natural = SC.pnl(t, "assumed", False), SC.pnl(t, "natural", False)
    assert assumed > natural
    assert abs(natural - ((1.18 - 0.92 - 0.0046) * 100)) < 1e-6
    assert SC.pnl(t, "natural", True) > 0          # the put leg: bought at 0.54 ask, bid 0.80 at the exit
    assert SC.pnl(t, "natural", True) != natural


def test_sessions_without_a_signal_count_and_verdicts_follow_the_precommitted_rules():
    rows = []
    for i in range(30):
        rows += day(f"d{i:02d}", (0.88, 0.92), (1.18, 1.22)) if i % 3 == 0 else [{"kind": "session", "day": f"d{i:02d}"}]
    sessions = len({r["day"] for r in rows if r["kind"] == "session"})
    ts = SC.trades(rows)
    base = SC.column("BASELINE", ts, sessions)
    colB = SC.column("B filter", ts, sessions)
    assert sessions == 30 and base["trades"] == 10
    assert SC.verdict(colB, base).startswith("HOLD")            # not strictly above the baseline it equals
    assert SC.verdict(SC.column("B+C overlap", ts, sessions), base) == "observational only"
    assert SC.verdict(SC.column("B filter", ts, 12), SC.column("BASELINE", ts, 12)).startswith("too early")


def test_candidate_d_is_scored_on_its_own_width_4_books_and_exits():
    rows = day("d1", (0.88, 0.92), (1.18, 1.22))
    sig = [r for r in rows if r["kind"] == "signal"][0]
    sig["books_w4"] = {"call": book(1.80, 1.88), "put": book(1.0, 1.1)}
    rows.append({"kind": "exit_D", "day": "d1", "reason": "EMA9_CUT", "leg": 1.0,
                 "books": {}, "books_w4": {"call": book(1.50, 1.58), "put": book(1.2, 1.3)}})
    t = SC.trades(rows)[0]
    assert abs(SC.pnl(t, "natural", False, "D") - ((1.50 - 1.88 - 0.0046) * 100)) < 1e-6
    assert SC.pnl(t, "natural", False, "base") != SC.pnl(t, "natural", False, "D")
    col = SC.column("D  B + w4 + EMA9 cut", [t], 1, "D")
    assert col[("natural", False)]["n"] == 1
    assert SC.verdict(col, SC.column("BASELINE", [t], 1)).startswith("too early")
