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


def _run(monkeypatch, vix=None, tnx=None):
    """One macro read with breadth down; a None reading means that request fails too."""
    async def boom():
        raise RuntimeError("504")

    def get(reading):
        def fetch():
            if reading is None:
                raise RuntimeError("no data")
            return reading
        return fetch

    recorded = []
    monkeypatch.setattr(nodes, "fetch_market_breadth", boom)
    monkeypatch.setattr(nodes, "fetch_vix", get(vix))
    monkeypatch.setattr(nodes, "fetch_tnx", get(tnx))
    monkeypatch.setattr(nodes, "fetch_oil", lambda: None)
    monkeypatch.setattr(nodes, "_record_macro_reading", lambda *a: recorded.append(a))
    monkeypatch.setattr(nodes, "_read_macro_cache", lambda: ("GOOD", 1.0, "none"))
    monkeypatch.setattr(nodes, "VIX_LEVEL_MAX", 22.0)
    return asyncio.run(nodes.market_signals_agent({})), recorded


def test_failed_vix_fetch_blocks_entries_but_not_the_cycle(monkeypatch):
    out, recorded = _run(monkeypatch, tnx=SimpleNamespace(level=4.0, change_bps=1.0, session_open=3.99))
    assert out["macro_halt"] is True
    assert "vix_level" in out["macro_block_reason"] and "vix_spike" in out["macro_block_reason"]
    assert out["tnx_change_bps"] == 1.0 and recorded == []


def test_failed_yield_fetch_is_not_a_halt(monkeypatch):
    out, recorded = _run(monkeypatch, vix=SimpleNamespace(level=15.0, change_pct=0.0, session_open=15.0))
    assert out["macro_halt"] is False
    assert out["yields_direction"] == "UNKNOWN"
    assert "tnx_change_bps" not in out and recorded == []
    assert "yields" not in out["macro_block_reason"]
