from trading_engine import chain_ladder as L


def test_build_row_keeps_sane_quotes_only():
    plan = {"A": ("c", 640.0), "B": ("c", 641.0), "C": ("p", 640.0), "D": ("p", 641.0)}
    q = {"A": {"bid": "1.10", "ask": "1.15"}, "B": {"bid": "0.60", "ask": "0.65"},
         "C": {"bid": "0.90", "ask": "0.85"},            # crossed: dropped
         "D": {"bid": None, "ask": "1"}}                  # unquoted: dropped
    row = L.build_row(640.4, q, plan, "t")
    assert row["c"] == {"640": [1.1, 1.15], "641": [0.6, 0.65]} and row["p"] == {}


def test_spread_price_uses_long_bid_minus_short_ask():
    row = {"c": {"640": [1.10, 1.15], "642": [0.40, 0.46]}, "p": {}}
    s = L.spread_price(row, True, 640.0, 642.0)
    assert s == {"bid": 0.64, "ask": 0.75, "mid": 0.695}
    assert L.spread_price(row, True, 640.0, 644.0) is None      # a missing leg: no price, not a guess
    assert L.spread_price(row, False, 640.0, 638.0) is None


def test_record_off_switch(monkeypatch):
    monkeypatch.setattr(L, "ENABLED", False)
    assert L.record() is None
