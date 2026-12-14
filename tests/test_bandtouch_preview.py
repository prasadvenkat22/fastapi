from datetime import time as dtime
from types import SimpleNamespace

from trading_engine import bandtouch_preview as B


def _sh():
    return B.new_shadow("2026-12-15", "call", 640.0, 642.0, 1.00, 641.0, "t")


def _run(sh, rets):
    out = {}
    for ret, t in rets:
        for v in sh["variants"]:
            r = B.step(v, ret, 1.0 + ret / 100.0, t)
            if r:
                out[v["name"]] = r
    return out


def test_grid_is_every_pair_and_each_exits_once():
    sh = _sh()
    assert len(sh["variants"]) == len(B.TAKE_PROFITS) * len(B.STOPS)
    out = _run(sh, [(10, dtime(10, 0)), (26, dtime(10, 1)), (-40, dtime(10, 2)), (-60, dtime(10, 3))])
    assert out["tp25_sl35"] == {"reason": "TP", "per_share": 0.26}          # +26% at the bid: the 25% take profit fires first
    assert out["tp15_sl20"]["reason"] == "TP"
    assert out["tp-_sl35"]["reason"] == "STOP" and out["tp-_sl35"]["per_share"] == -0.4
    assert "tp-_sl-" not in out                                            # no TP, no stop: held to FORCE


def test_no_stop_no_tp_holds_to_force_and_variants_never_exit_twice():
    sh = _sh()
    out = _run(sh, [(-70, dtime(11, 0)), (30, dtime(15, 45))])
    assert out["tp-_sl-"] == {"reason": "FORCE", "per_share": 0.3}
    assert _run(sh, [(-90, dtime(15, 50))]) == {}                          # everything already closed


def test_start_ignores_other_playbooks_and_writes_a_shadow(monkeypatch, tmp_path):
    monkeypatch.setattr(B, "PATH", str(tmp_path / "s.jsonl"))
    monkeypatch.setattr(B, "STATE_PATH", str(tmp_path / "st.json"))
    pos = lambda pb: SimpleNamespace(playbook=pb, strategy="BULL_CALL_SPREAD", long_strike=640.0, short_strike=642.0, entry_net_debit=0.9)
    B.start(pos("PDHL:BREAKOUT"), 0.9)
    assert B._load()["shadows"] == []
    B.start(pos("BAND_TOUCH:TOUCH"), 0.91)
    sh = B._load()["shadows"]
    assert len(sh) == 1 and sh[0]["entry"] == 0.91 and sh[0]["cp"] == "call"
