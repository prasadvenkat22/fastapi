"""The ladder recorder must not write the pre-open 09:30 row (stale spot)."""
from datetime import datetime
from zoneinfo import ZoneInfo

from trading_engine import chain_ladder as CL

NY = ZoneInfo("America/New_York")


def test_no_row_at_0930_and_a_row_after(monkeypatch, tmp_path):
    monkeypatch.setattr(CL, "ENABLED", True)
    monkeypatch.setattr(CL, "PATH", str(tmp_path / "l.jsonl"))
    calls = []
    import trading_engine.data_feed as DF
    monkeypatch.setattr(DF, "fetch_qqq_spot", lambda: calls.append(1) or 650.0)
    CL.record(datetime(2026, 12, 21, 9, 30, 20, tzinfo=NY))
    assert calls == []                         # returned before touching the feed
    assert CL.FIRST_ROW.strftime("%H:%M") == "09:31"
    CL.record(datetime(2026, 12, 21, 9, 31, 5, tzinfo=NY))
    assert calls == [1]                         # now it reads the feed (the rest is swallowed with no network)
