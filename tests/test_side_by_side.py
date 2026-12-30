"""TRADING_SIDE_BY_SIDE: the squeeze holds its own spread beside the pullback's."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from models_pgdb.trading_models import OpenPosition, TradeHistory
from trading_engine import exit_rules as XR, nodes, service, tradier_orders

PB, SQ = "PULLBACK9:TREND", "SQUEEZE:COIL5"


class DB:
    def __init__(self, *rows):
        self.rows, self.history = list(rows), []

    def query(self, model):
        return SimpleNamespace(all=lambda: list(self.rows), first=lambda: (self.rows or [None])[0])

    def add(self, obj):
        if isinstance(obj, OpenPosition):
            self.rows.append(obj)
        elif isinstance(obj, TradeHistory):
            self.history.append(obj)

    def delete(self, row):
        self.rows.remove(row)

    def flush(self): pass

    def commit(self): pass


def row(playbook, long, short, strategy="BULL_CALL_SPREAD", age_min=30):
    return OpenPosition(strategy=strategy, underlying="QQQ", quantity=1, long_strike=long, short_strike=short,
                        entry_net_debit=1.0, playbook=playbook, peak_return_pct=0.0,
                        opened_at=datetime.now(timezone.utc) - timedelta(minutes=age_min))


@pytest.fixture
def engine(monkeypatch):
    """The cycle with prices, the graph and the decision rules stubbed. plan[slot] says what that slot does."""
    plan, seen = {}, []

    def decide(state, broker):
        held = broker.get_open_position()
        seen.append((broker.slot, getattr(held, "playbook", None), broker.no_entry))
        do = plan.get(broker.slot)
        if do == "sell" and held is not None:
            broker.sell_all("QQQ")
            return {"execution_status": "SELL_ALL", "exit_reason": "TAKE_PROFIT", "playbook": ""}
        if isinstance(do, tuple) and held is None and not broker.no_entry:
            playbook, long, short = do
            broker.place_bull_call_spread("QQQ", 1, long, short, 1.0, playbook)
            return {"execution_status": "BUY_CALL_SPREAD", "exit_reason": "", "playbook": playbook}
        return {"execution_status": "HOLD", "exit_reason": "", "playbook": ""}

    async def graph(broker):
        return {"market_sentiment": "OK", **decide({}, broker)}

    monkeypatch.setattr(service, "run_trading_cycle", graph)
    monkeypatch.setattr(service, "execution_risk_agent", decide)
    monkeypatch.setattr(service, "fetch_qqq_spot", lambda: 700.0)
    monkeypatch.setattr(service, "log_price_divergence", lambda *a, **k: None)
    monkeypatch.setattr(service.position_recorder, "record_position", lambda *a, **k: None)
    monkeypatch.setattr(service.position_recorder, "record_open", lambda *a, **k: None)
    monkeypatch.setattr(service.position_recorder, "record_close", lambda *a, **k: None)
    monkeypatch.setattr(service.weekly_shadow, "observe", lambda db: None)
    monkeypatch.setattr(service, "current_equity", lambda _b: SimpleNamespace(equity=400.0))

    async def store(**k): pass

    monkeypatch.setattr(service, "store_trade_setup", store)
    monkeypatch.setattr(service, "VoyageEmbeddings", lambda: None)
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", False)
    monkeypatch.setenv("TRADING_SIDE_BY_SIDE", "true")
    return plan, seen


def run(db):
    return asyncio.run(service.execute_and_persist_cycle(db))


def test_pullback_opens_while_the_squeeze_holds(engine):
    plan, seen = engine
    db = DB(row(SQ, 700, 702))
    plan["main"] = (PB, 699.0, 701.0)
    run(db)
    assert sorted(r.playbook for r in db.rows) == [PB, SQ]
    assert seen == [("squeeze", SQ, False), ("main", None, False)]     # the held spread is checked first


def test_each_slot_closes_only_its_own_row(engine):
    plan, _ = engine
    db = DB(row(PB, 700, 702), row(SQ, 701, 703))
    plan["squeeze"] = "sell"
    state = run(db)
    assert [r.playbook for r in db.rows] == [PB]
    assert [t.playbook for t in db.history] == [SQ]
    assert state["exit_reason"] == "TAKE_PROFIT"


def test_colliding_entry_is_skipped_and_an_identical_one_is_not(engine):
    plan, _ = engine
    db = DB(row(PB, 700, 702))
    plan["squeeze"] = (SQ, 702.0, 704.0)          # would buy the 702 the pullback sold
    run(db)
    assert [r.playbook for r in db.rows] == [PB]
    plan["squeeze"] = (SQ, 700.0, 702.0)
    run(db)
    assert sorted(r.playbook for r in db.rows) == [PB, SQ]


def test_off_means_one_position(engine, monkeypatch):
    plan, seen = engine
    monkeypatch.setenv("TRADING_SIDE_BY_SIDE", "false")
    run(DB(row(SQ, 700, 702)))
    assert seen == [(None, SQ, False)]


def test_switched_off_with_two_open_both_are_still_managed_and_nothing_new_opens(engine, monkeypatch):
    plan, _ = engine
    monkeypatch.setenv("TRADING_SIDE_BY_SIDE", "false")
    db = DB(row(PB, 700, 702), row(SQ, 701, 703))
    plan["main"] = "sell"
    run(db)
    assert [r.playbook for r in db.rows] == [SQ]
    plan["main"] = (PB, 699.0, 701.0)
    db2 = DB(row(PB, 700, 702), row(SQ, 701, 703))
    plan["main"], plan["squeeze"] = "sell", (SQ, 690.0, 692.0)
    run(db2)
    assert [r.playbook for r in db2.rows] == [SQ]


def test_reconcile_names_every_open_leg_to_the_orphan_manager(monkeypatch):
    got = []
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(tradier_orders, "check_fill", lambda s, l: {"naked": False, "complete": True})
    monkeypatch.setattr(service.orphans, "review", lambda engine_symbols=None: got.append(engine_symbols) or [])
    service._reconcile([row(PB, 700, 702), row(SQ, 701, 703, age_min=0)])     # one brand new
    assert len(got) == 1 and len(got[0]) == 4


def test_two_stop_clocks_do_not_reset_each_other(monkeypatch, tmp_path):
    monkeypatch.setattr(XR, "ENGINE_CLOCK_PATH", str(tmp_path / "clock.json"))
    XR.save_engine_clock("a", {"stop_since": "1"})
    XR.save_engine_clock("b", {"stop_since": "2"})
    XR.save_engine_clock("a", {"stop_since": "1"})
    assert XR.load_engine_clock("a")["stop_since"] == "1" and XR.load_engine_clock("b")["stop_since"] == "2"


@pytest.mark.parametrize("slot,no_entry,expected", [
    (None, False, ["orb", "pdhl", "sq"]), ("main", False, ["orb", "pdhl"]),
    ("squeeze", False, ["sq"]), ("squeeze", True, []), ("main", True, []),
])
def test_each_slot_enters_only_its_own_models(monkeypatch, tmp_path, slot, no_entry, expected):
    called = []
    for name, tag in (("_orb_entry", "orb"), ("_pdhl_entry", "pdhl"), ("_squeeze_entry", "sq")):
        monkeypatch.setattr(nodes, name, lambda *a, _t=tag: called.append(_t))
    monkeypatch.setattr(nodes, "window_for", lambda: None)
    monkeypatch.setattr(nodes, "is_past_force_close", lambda: False)
    monkeypatch.setattr(nodes, "KILL_SWITCH_PATH", str(tmp_path / "none"))
    broker = nodes.default_mock_broker()
    broker.sell_all("QQQ")
    broker.slot, broker.no_entry = slot, no_entry
    nodes.execution_risk_agent({}, broker=broker)
    assert called == expected


def test_a_held_squeeze_is_checked_before_the_pullback_may_order(engine):
    """An entry order rests for seconds, so the slot holding a spread runs first."""
    plan, seen = engine
    plan["main"] = (PB, 682.0, 684.0)
    db = DB(row(SQ, 690.0, 692.0))
    asyncio.run(service.execute_and_persist_cycle(db))
    assert [s[0] for s in seen] == ["squeeze", "main"]
    assert sorted(r.playbook for r in db.rows) == sorted([SQ, PB])


def test_a_held_pullback_is_still_checked_first(engine):
    _, seen = engine
    asyncio.run(service.execute_and_persist_cycle(DB(row(PB, 682.0, 684.0))))
    assert [s[0] for s in seen] == ["main", "squeeze"]


def test_slope_band_touch_gets_a_third_slot_beside_the_pullback(engine, monkeypatch):
    from trading_engine import nodes
    monkeypatch.setattr(nodes, "BAND_TOUCH_SLOPE_MODE", True)
    plan, seen = engine
    db = DB(row(PB, 700, 702))
    plan["band"] = ("BAND_TOUCH:TOUCH", 699.0, 701.0)
    run(db)
    assert sorted(r.playbook for r in db.rows) == sorted(["BAND_TOUCH:TOUCH", PB])
    assert [s[0] for s in seen] == ["main", "squeeze", "band"]
    seen.clear()
    run(db)
    assert [s[:2] for s in seen] == [("main", PB), ("band", "BAND_TOUCH:TOUCH"), ("squeeze", None)]
