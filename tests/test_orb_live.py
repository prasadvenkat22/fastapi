"""Live ORB: off by default, guarded entry, structural stop and EMA9 cut, no take profit for ORB positions."""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from trading_engine import exit_rules as XR
from trading_engine import nodes, orb_live as OL, playbook as PB, tradier_orders
from trading_engine.broker import MockBrokerClient, MockSpreadPosition

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 9, 55, tzinfo=NY)
DAY = "2026-12-14"
SIG = {"day": DAY, "signal": {"call": True, "stop": 649.5, "entry_spot": 652.4, "bar": "2026-12-14T09:45:00"},
       "ctx": {"atr14": 6.0, "atr10": 6.0, "prior_range": 4.0}}


def test_shipped_default_is_off_and_settings_exist():
    assert OL.ENABLED is False
    from trading_engine import settings_overrides as so
    assert so.BY_KEY["TRADING_ORB_LIVE"].default == "false"
    assert so.BY_KEY["TRADING_ORB_LIVE_MAX_DEBIT"].default == "2.5"


def test_candidate_needs_enabled_filter_b_unused_day_and_time():
    assert OL.candidate(NOW, enabled=False, preview_state=SIG, live_state={}) is None
    c = OL.candidate(NOW, enabled=True, preview_state=SIG, live_state={})
    assert c["call"] is True and c["stop"] == 649.5
    assert OL.candidate(NOW, enabled=True, preview_state=SIG, live_state={"attempted": True}) is None
    wide = dict(SIG, ctx={"atr14": 6.0, "atr10": 6.0, "prior_range": 7.0})            # filter B fails
    assert OL.candidate(NOW, enabled=True, preview_state=wide, live_state={}) is None
    assert OL.candidate(NOW.replace(hour=11), enabled=True, preview_state=SIG, live_state={}) is None
    assert OL.candidate(NOW, enabled=True, preview_state=dict(SIG, day="2026-12-11"), live_state={}) is None


def test_width_setting_defaults_to_2_and_rejects_nonsense(monkeypatch):
    monkeypatch.delenv("TRADING_ORB_LIVE_WIDTH", raising=False)
    assert OL.width() == 2.0
    monkeypatch.setenv("TRADING_ORB_LIVE_WIDTH", "4")
    assert OL.width() == 4.0
    for bad in ("0", "9", "x"):
        monkeypatch.setenv("TRADING_ORB_LIVE_WIDTH", bad)
        assert OL.width() == 2.0


def test_structural_stop_levels():
    assert OL.structural_stop_hit(True, 649.4, 649.5) and not OL.structural_stop_hit(True, 650.0, 649.5)
    assert OL.structural_stop_hit(False, 653.1, 653.0) and not OL.structural_stop_hit(False, 652.0, 653.0)


def _orb_pos(value, call=True):
    return MockSpreadPosition(strategy="BULL_CALL_SPREAD" if call else "BEAR_PUT_SPREAD", underlying="QQQ", quantity=1,
                              long_strike=652.0, short_strike=656.0 if call else 648.0, entry_net_debit=2.00,
                              current_net_value=value, playbook=OL.PLAYBOOK, peak_return_pct=0.0,
                              opened_at="2026-12-14T14:00:00+00:00")


def _manage(monkeypatch, tmp_path, value, band, stop=649.5):
    monkeypatch.setattr(OL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    OL.save_state({"day": datetime.now(NY).strftime("%Y-%m-%d"), "stop": stop, "attempted": True})
    monkeypatch.setattr(nodes, "is_past_force_close", lambda *a, **k: False)
    monkeypatch.setattr(nodes, "_is_within_opening_warmup", lambda: False)
    monkeypatch.setattr(nodes, "_stop_confirmed", lambda *a: False)
    monkeypatch.setattr(nodes, "_band_touch", lambda: band)
    monkeypatch.setattr(PB, "ENGINE_TAKE_PROFIT_PCT", 40.0)
    monkeypatch.setattr(nodes, "_orb_entry", lambda *a, **k: None)
    return nodes.execution_risk_agent({}, MockBrokerClient(position=_orb_pos(value)))


BAND_OK = {"spot": 653.0, "mid": 651.0, "ema9": 652.0, "last_close": 652.8}


def test_orb_position_holds_in_a_trend_and_ignores_the_engine_take_profit(monkeypatch, tmp_path):
    # +60% return would trip the engine's +40% take profit; an ORB position must keep running.
    assert not _manage(monkeypatch, tmp_path, 3.20, BAND_OK).get("exit_reason")


def test_orb_structural_stop_and_ema9_cut_at_any_return(monkeypatch, tmp_path):
    assert _manage(monkeypatch, tmp_path, 1.70, dict(BAND_OK, spot=649.4)).get("exit_reason") == "ORB_STOP"
    assert _manage(monkeypatch, tmp_path, 1.70, dict(BAND_OK, last_close=651.5)).get("exit_reason") == "ORB_EMA9_CUT"   # a losing trade, still cut
    assert _manage(monkeypatch, tmp_path, 2.40, dict(BAND_OK, last_close=651.5)).get("exit_reason") == "ORB_EMA9_CUT"   # and a winning one


def test_orb_backstop_is_wide_and_a_dead_feed_does_not_crash(monkeypatch, tmp_path):
    assert OL.backstop_pct() == -60.0
    assert not _manage(monkeypatch, tmp_path, 1.50, None).get("exit_reason")        # -25%, no band: only the backstop could act


def test_entry_is_refused_when_disabled_or_unaffordable(monkeypatch, tmp_path):
    monkeypatch.setattr(OL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    broker = MockBrokerClient(position=None, available_cash=500)
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(OL, "ENABLED", False)
    assert nodes._orb_entry(broker, NOW, False, False) is None and broker.get_open_position() is None
    monkeypatch.setattr(OL, "ENABLED", True)
    monkeypatch.setattr(OL, "candidate", lambda now, **k: {"call": True, "stop": 649.5, "entry_spot": 652.4, "bar": "b", "day": DAY})
    monkeypatch.setattr(nodes, "current_equity", lambda b: SimpleNamespace(halted=False, equity=500.0))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: 652.4)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda *a, **k: {})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, per: 0)               # $76 account: cannot afford it
    assert nodes._orb_entry(broker, NOW, False, False) is None and broker.get_open_position() is None
    assert OL.load_state(DAY)["attempted"] is True                                      # one attempt a day, even refused


def test_entry_places_one_contract_width_4_when_every_guard_passes(monkeypatch, tmp_path):
    monkeypatch.setattr(OL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    broker = MockBrokerClient(position=None, available_cash=500)
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(OL, "ENABLED", True)
    monkeypatch.setattr(OL, "candidate", lambda now, **k: {"call": True, "stop": 649.5, "entry_spot": 652.4, "bar": "b", "day": DAY})
    monkeypatch.setattr(nodes, "current_equity", lambda b: SimpleNamespace(halted=False, equity=500.0))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: 652.4)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda *a, **k: {})
    monkeypatch.setattr(nodes, "chain_vertical", lambda *a, **k: {"ask": 1.90, "bid": 1.80, "mid": 1.85})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, per: q)
    out = nodes._orb_entry(broker, NOW, False, False)
    pos = broker.get_open_position()
    assert out == ("BUY_CALL_SPREAD", OL.PLAYBOOK)
    assert pos.quantity == 1 and pos.long_strike == 652.0 and pos.short_strike == 654.0 and pos.entry_net_debit == 1.90
    assert OL.load_state(DAY)["stop"] == 649.5


def test_entry_is_refused_above_the_price_cap_or_with_a_position_open(monkeypatch, tmp_path):
    monkeypatch.setattr(OL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(OL, "ENABLED", True)
    monkeypatch.setattr(OL, "candidate", lambda now, **k: {"call": False, "stop": 653.0, "entry_spot": 650.0, "bar": "b", "day": DAY})
    monkeypatch.setattr(nodes, "current_equity", lambda b: SimpleNamespace(halted=False, equity=500.0))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: 650.0)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda *a, **k: {})
    monkeypatch.setattr(nodes, "chain_vertical", lambda *a, **k: {"ask": 2.80, "bid": 2.7, "mid": 2.75})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, per: q)
    broker = MockBrokerClient(position=None, available_cash=500)
    assert nodes._orb_entry(broker, NOW, False, False) is None                         # $2.80 > the $2.50 cap
    busy = MockBrokerClient(position=_orb_pos(2.0), available_cash=500)
    assert nodes._orb_entry(busy, NOW, False, False) is None                           # never opens over a position


def test_pullback_position_is_sold_at_its_take_profit(monkeypatch, tmp_path):
    from trading_engine import pullback9
    monkeypatch.setattr(OL, "PLAYBOOK", pullback9.PLAYBOOK)          # _orb_pos builds the position with this playbook
    monkeypatch.setenv("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "40")
    monkeypatch.setattr(nodes, "window_for", lambda *a, **k: None)   # exits only: no band-touch entry read, whatever the clock says
    assert _manage(monkeypatch, tmp_path, 2.90, BAND_OK).get("exit_reason") == "TAKE_PROFIT"      # +45% on a 2.00 debit
    assert not _manage(monkeypatch, tmp_path, 2.60, BAND_OK).get("exit_reason")                   # +30%: held


def test_pullback_breakeven_after_the_arm_level(monkeypatch, tmp_path):
    from trading_engine import pullback9
    monkeypatch.setattr(OL, "PLAYBOOK", pullback9.PLAYBOOK)
    monkeypatch.setenv("TRADING_PULLBACK9_BREAKEVEN_ARM_PCT", "25")
    assert pullback9.breakeven_hit(pullback9.PLAYBOOK, 26.0, 0.0)
    assert not pullback9.breakeven_hit(pullback9.PLAYBOOK, 24.0, -5.0)        # never armed
    assert not pullback9.breakeven_hit(pullback9.PLAYBOOK, 30.0, 1.0)         # still green
    assert not pullback9.breakeven_hit("ORB_D:BREAKOUT", 30.0, -5.0)
    pos = _orb_pos(1.95)                                                      # -2.5% on a 2.00 debit
    pos.peak_return_pct = 30.0
    monkeypatch.setattr(nodes, "_band_touch", lambda: BAND_OK)
    monkeypatch.setattr(nodes, "is_past_force_close", lambda *a, **k: False)
    monkeypatch.setattr(nodes, "_is_within_opening_warmup", lambda: False)
    monkeypatch.setattr(nodes, "_orb_entry", lambda *a, **k: None)
    assert nodes.execution_risk_agent({}, MockBrokerClient(position=pos)).get("exit_reason") == "BREAKEVEN"
