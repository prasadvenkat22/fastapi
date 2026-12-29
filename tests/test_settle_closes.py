"""A close that fills after the engine stopped waiting is corrected, so it counts toward the next trade."""
import json

from trading_engine import position_recorder as PR, pullback9 as P


def _journal(tmp_path, monkeypatch, *rows):
    path = tmp_path / "trades.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(PR, "TRADES_PATH", str(path))


def _close(filled, dollars, **extra):
    return {"t": "2026-12-28T18:31:23+00:00", "kind": "close", "playbook": P.PLAYBOOK, "strategy": "BULL_CALL_SPREAD",
            "entry": 0.5, "qty": 1, "filled": filled, "rejected": False, "realized_dollars": dollars, **extra}


def test_a_late_fill_is_recorded_and_then_counts(tmp_path, monkeypatch):
    _journal(tmp_path, monkeypatch, _close(False, 47.0, order_id=7), _close(True, 6.0))
    assert P.chain_cap(P._closes("2026-12-28"), 4) == 2                      # the bug: only one close seen
    assert PR.settle_closes(lambda oid: {"status": "filled", "avg_fill_price": -1.01}, "2026-12-28") == 1
    done = P._closes("2026-12-28")
    assert [r["realized_dollars"] for r in done] == [51.0, 6.0]
    assert P.chain_cap(done, 4) == 3
    assert PR.settle_closes(lambda oid: 1 / 0, "2026-12-28") == 0             # nothing left to ask about


def test_an_order_still_working_stays_unconfirmed(tmp_path, monkeypatch):
    _journal(tmp_path, monkeypatch, _close(False, 47.0, order_id=7))
    assert PR.settle_closes(lambda oid: {"status": "open"}, "2026-12-28") == 0
    assert P._closes("2026-12-28") == []
