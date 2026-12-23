"""The squeeze forward test: signal and paper exits."""
from datetime import datetime, time as dtime, timedelta

from trading_engine import squeeze_preview as S


def _bars(last_close: float, spread: float = 0.5, drift: float = 0.0) -> list:
    """A flat coil (tight closes, wider high-low) ending at 11:00 with one bar at `last_close`."""
    start = datetime(2026, 12, 22, 8, 30)
    closes = [100.0 + drift * (i - 29) + (0.02 if i % 2 else -0.02) for i in range(30)] + [last_close]
    return [{"time": (start + timedelta(minutes=5 * i)).strftime("%Y-%m-%dT%H:%M:%S"), "high": c + spread,
             "low": c - spread, "close": c, "volume": 100.0} for i, c in enumerate(closes)]


def test_signal_needs_the_coil_and_the_break():
    assert S.signal(_bars(101.0)) is True
    assert S.signal(_bars(99.0)) is False
    assert S.signal(_bars(100.0)) is None                     # no break
    assert S.signal(_bars(103.0, spread=0.001, drift=0.5)) is None   # a trend: bands outside Keltner, no coil


def test_paper_exits():
    def state():
        return {"open": [{"side": "call", "chosen": True, "entry": 1.0, "spot": 100, "armed": False, "bar": "b"}]}

    st = state()
    assert S.mark(st, {"call": {"bid": 1.1}}, dtime(11, 0)) == [] and st["open"]
    assert S.mark(st, {"call": {"bid": 1.4}}, dtime(11, 1)) == []
    assert S.mark(st, {"call": {"bid": 2.0}}, dtime(11, 2))[0]["reason"] == "TARGET" and not st["open"]
    st = state()
    assert S.mark(st, {"call": {"bid": 0.6}}, dtime(11, 0))[0]["reason"] == "STOP" and st["losses"] == 1
    st = state()
    S.mark(st, {"call": {"bid": 1.3}}, dtime(11, 0))
    assert S.mark(st, {"call": {"bid": 0.99}}, dtime(11, 1))[0]["reason"] == "BREAKEVEN"
    assert S.mark(state(), {"call": {"bid": 1.0}}, dtime(15, 45))[0]["reason"] == "FORCE"
