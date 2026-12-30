"""A breadth request that fails must not stop the cycle: the exit checks run after this node."""
import asyncio
from types import SimpleNamespace

from trading_engine import nodes


def test_failed_breadth_fetch_does_not_stop_the_cycle(monkeypatch):
    async def boom():
        raise RuntimeError("504 Gateway Time-out")

    recorded = []
    monkeypatch.setattr(nodes, "fetch_market_breadth", boom)
    monkeypatch.setattr(nodes, "record_and_summarize", recorded.append)
    monkeypatch.setattr(nodes, "fetch_vix", lambda: SimpleNamespace(level=15.0, change_pct=0.0, session_open=15.0))
    monkeypatch.setattr(nodes, "fetch_tnx", lambda: SimpleNamespace(level=4.0, change_bps=0.0, session_open=4.0))
    monkeypatch.setattr(nodes, "fetch_oil", lambda: None)
    monkeypatch.setattr(nodes, "_record_macro_reading", lambda *a: None)
    monkeypatch.setattr(nodes, "_read_macro_cache", lambda: ("GOOD", 1.0, "none"))

    out = asyncio.run(nodes.market_signals_agent({}))

    assert out["breadth_unavailable"] is True
    assert out["macro_halt"] is False
    assert "breadth" in out["macro_block_reason"]
    assert "breadth_net_ratio" not in out and "breadth_addq" not in out
    assert recorded == []          # no made-up reading goes into the history
