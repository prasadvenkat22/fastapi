"""Live PDHL: off by default, guarded entry, underlying stop, no take profit / profit lock for PDHL positions."""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from trading_engine import nodes, pdhl_live as PL, playbook as PB, tradier_orders
from trading_engine.broker import MockBrokerClient, MockSpreadPosition

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 14, 10, 5, tzinfo=NY)
DAY = "2026-12-14"
SIG = {"day": DAY, "signal": {"call": True, "spot": 652.4, "atr10": 8.0, "bar": "2026-12-14T10:00:00", "at": NOW.timestamp() - 120}}


def test_shipped_default_is_off_and_settings_exist():
    assert PL.ENABLED is False
    from trading_engine import settings_overrides as so
    assert so.BY_KEY["TRADING_PDHL_LIVE"].default == "false"
    assert so.BY_KEY["TRADING_PDHL_LIVE_MAX_DEBIT"].default == "1.5"


def test_candidate_needs_enabled_fresh_signal_unused_day_and_time():
    assert PL.candidate(NOW, enabled=False, preview_state=SIG, live_state={}) is None
    c = PL.candidate(NOW, enabled=True, preview_state=SIG, live_state={})
    assert c["call"] is True and abs(c["stop"] - (652.4 - 0.2 * 8.0)) < 1e-9 and c["atr10"] == 8.0
    p = PL.candidate(NOW, enabled=True, preview_state=dict(SIG, signal=dict(SIG["signal"], call=False)), live_state={})
    assert abs(p["stop"] - (652.4 + 1.6)) < 1e-9                                       # a put's stop is above
    assert PL.candidate(NOW, enabled=True, preview_state=SIG, live_state={"attempted": True}) is None
    stale = dict(SIG, signal=dict(SIG["signal"], at=NOW.timestamp() - 601))
    assert PL.candidate(NOW, enabled=True, preview_state=stale, live_state={}) is None
    assert PL.candidate(NOW.replace(hour=14), enabled=True, preview_state=SIG, live_state={}) is None
    assert PL.candidate(NOW, enabled=True, preview_state=dict(SIG, day="2026-12-11"), live_state={}) is None
    no_atr = dict(SIG, signal=dict(SIG["signal"], atr10=None))
    assert PL.candidate(NOW, enabled=True, preview_state=no_atr, live_state={}) is None


def test_stop_levels_and_settings_validation(monkeypatch):
    assert PL.stop_hit(True, 650.7, 650.8) and not PL.stop_hit(True, 651.0, 650.8)
    assert PL.stop_hit(False, 654.1, 654.0) and not PL.stop_hit(False, 653.0, 654.0)
    monkeypatch.delenv("TRADING_PDHL_LIVE_WIDTH", raising=False)
    assert PL.width() == 2.0 and PL.max_debit() == 1.5 and PL.backstop_pct() == -60.0
    for bad in ("0", "9", "x"):
        monkeypatch.setenv("TRADING_PDHL_LIVE_WIDTH", bad)
        assert PL.width() == 2.0


def _pos(value, call=True):
    return MockSpreadPosition(strategy="BULL_CALL_SPREAD" if call else "BEAR_PUT_SPREAD", underlying="QQQ", quantity=1,
                              long_strike=652.0, short_strike=654.0 if call else 650.0, entry_net_debit=1.00,
                              current_net_value=value, playbook=PL.PLAYBOOK, peak_return_pct=0.0,
                              opened_at="2026-12-14T15:00:00+00:00")


def _manage(monkeypatch, tmp_path, value, band, stop=650.8, call=True):
    monkeypatch.setattr(PL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    PL.save_state({"day": datetime.now(NY).strftime("%Y-%m-%d"), "stop": stop, "attempted": True})
    monkeypatch.setattr(nodes, "is_past_force_close", lambda *a, **k: False)
    monkeypatch.setattr(nodes, "_is_within_opening_warmup", lambda: False)
    monkeypatch.setattr(nodes, "_stop_confirmed", lambda *a: False)
    monkeypatch.setattr(nodes, "_band_touch", lambda: band)
    monkeypatch.setattr(PB, "ENGINE_TAKE_PROFIT_PCT", 40.0)
    monkeypatch.setattr(nodes, "_orb_entry", lambda *a, **k: None)
    monkeypatch.setattr(nodes, "_pdhl_entry", lambda *a, **k: None)
    return nodes.execution_risk_agent({}, MockBrokerClient(position=_pos(value, call)))


BAND = {"spot": 653.5, "mid": 651.0, "ema9": 652.0, "last_close": 651.0}        # last_close under the EMA9: a PDHL position ignores it


def test_pdhl_position_runs_past_the_engine_take_profit_and_ignores_the_ema9(monkeypatch, tmp_path):
    assert not _manage(monkeypatch, tmp_path, 1.90, BAND).get("exit_reason")        # +90%: the engine's +40% take profit must not fire


def test_pdhl_underlying_stop_fires_at_any_return_and_a_dead_feed_does_not_crash(monkeypatch, tmp_path):
    assert _manage(monkeypatch, tmp_path, 1.40, dict(BAND, spot=650.7)).get("exit_reason") == "PDHL_STOP"      # in profit, underlying stopped
    assert _manage(monkeypatch, tmp_path, 0.80, dict(BAND, spot=654.5), stop=654.0, call=False).get("exit_reason") == "PDHL_STOP"
    assert not _manage(monkeypatch, tmp_path, 0.80, None).get("exit_reason")        # -20%, no band: only the -60% backstop could act


def _guards(monkeypatch, tmp_path, ask=1.20, qty_ok=True, spot=652.4):
    monkeypatch.setattr(PL, "LIVE_STATE_PATH", str(tmp_path / "s.json"))
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", True)
    monkeypatch.setattr(PL, "ENABLED", True)
    monkeypatch.setenv("TRADING_BUCKET_QQQ_0DTE", "true")
    monkeypatch.setattr(PL, "candidate", lambda now, **k: {"call": True, "stop": 650.8, "entry_spot": 652.4, "atr10": 8.0, "bar": "b", "day": DAY})
    monkeypatch.setattr(nodes, "current_equity", lambda b: SimpleNamespace(halted=False, equity=500.0))
    monkeypatch.setattr(nodes, "fetch_qqq_spot", lambda: spot)
    monkeypatch.setattr(nodes, "fetch_option_chain", lambda *a, **k: {})
    monkeypatch.setattr(nodes, "chain_vertical", lambda *a, **k: {"ask": ask, "bid": ask - 0.05, "mid": ask - 0.02})
    monkeypatch.setattr(nodes, "cap_to_buying_power", lambda q, per: q if qty_ok else 0)


def test_entry_places_one_contract_width_2_when_every_guard_passes(monkeypatch, tmp_path):
    _guards(monkeypatch, tmp_path)
    broker = MockBrokerClient(position=None, available_cash=500)
    out = nodes._pdhl_entry(broker, NOW, False, False)
    pos = broker.get_open_position()
    assert out == ("BUY_CALL_SPREAD", PL.PLAYBOOK)
    assert pos.quantity == 1 and pos.long_strike == 652.0 and pos.short_strike == 654.0 and pos.entry_net_debit == 1.20
    assert PL.load_state(DAY)["stop"] == 650.8


def test_entry_refusals_each_use_up_the_day(monkeypatch, tmp_path):
    for kw in (dict(ask=1.80), dict(qty_ok=False), dict(spot=654.0)):               # over the cap / unaffordable / chased 1.6 > 0.8
        _guards(monkeypatch, tmp_path, **kw)
        broker = MockBrokerClient(position=None, available_cash=500)
        assert nodes._pdhl_entry(broker, NOW, False, False) is None and broker.get_open_position() is None, kw
        assert PL.load_state(DAY)["attempted"] is True


def test_entry_respects_the_qqq_0dte_bucket_and_keeps_the_day_unspent(monkeypatch, tmp_path):
    _guards(monkeypatch, tmp_path)
    monkeypatch.setenv("TRADING_BUCKET_QQQ_0DTE", "false")
    broker = MockBrokerClient(position=None, available_cash=500)
    assert nodes._pdhl_entry(broker, NOW, False, False) is None and broker.get_open_position() is None
    assert not PL.load_state(DAY).get("attempted")                                  # turning the bucket on later still allows today's entry
    monkeypatch.setenv("TRADING_BUCKET_QQQ_0DTE", "true")
    assert nodes._pdhl_entry(broker, NOW, False, False) is not None


def test_entry_never_opens_over_a_position_disabled_or_without_live_orders(monkeypatch, tmp_path):
    _guards(monkeypatch, tmp_path)
    assert nodes._pdhl_entry(MockBrokerClient(position=_pos(1.0), available_cash=500), NOW, False, False) is None
    monkeypatch.setattr(tradier_orders, "LIVE_ORDERS", False)
    broker = MockBrokerClient(position=None, available_cash=500)
    assert nodes._pdhl_entry(broker, NOW, False, False) is None and broker.get_open_position() is None
    monkeypatch.undo()
    assert nodes._pdhl_entry(MockBrokerClient(position=None, available_cash=500), NOW, False, False) is None   # ENABLED false by default
