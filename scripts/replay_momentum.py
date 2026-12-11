"""Backtest the three pasted momentum strategies on the cached 1-minute QQQ bars, priced like the band replay.

Strategies (pasted 2026-12-10): rider (15m SMA20 slope + VWAP, 5m 9EMA/20SMA pullback bounce, MACD/ADX),
orb (opening-range breakout + VWAP), squeeze (BB inside KC, close above VWAP and upper BB, RSI 55-75).
Spreads: 1 contract ATM debit vertical, width 2, chain_pricer values, fills "cost" (mid -/+ 0.01 + fees).

NOT TESTABLE with the cached bars (no volume, no $TICK, no macro calendar here): the volume filters, the
$TICK/mega-cap breadth filter, the macro blackout. VWAP is the equal-weight average of the typical price
(a proxy). Each strategy is also run INVERTED (opposite side) as a control: if both lose, there is no edge.

    python scripts/replay_momentum.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, time as dtime, timedelta

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import replay_band_touch as R  # noqa: E402

WIDTH, HALF, FEES = 2.0, 0.01, R.FEES
STOP_PCT, TIME_MIN, TIME_MOVE = -15.0, 20, 5.0       # rider: option stop; time stop unless +5% in 20 min
LAST_ENTRY, FORCE = dtime(14, 45), dtime(15, 45)
CHOP = (dtime(11, 45), dtime(13, 30))


def _ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def indicators(bars: pd.DataFrame) -> tuple:
    """5-minute frame (index = bar END time) and 15-minute frame, continuous across days."""
    out = {}
    for rule in ("5min", "15min"):
        parts = []
        for d, g in bars.groupby(bars.index.date):
            r = g.resample(rule, origin=g.index[0].normalize() + pd.Timedelta(hours=9, minutes=30)).agg(
                {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
            r["end"] = r.index + pd.Timedelta(rule)
            parts.append(r)
        out[rule] = pd.concat(parts)
    f5, f15 = out["5min"], out["15min"]
    c, h, l = f5["Close"], f5["High"], f5["Low"]
    f5["ema9"], f5["sma20"] = _ema(c, 9), c.rolling(20).mean()
    macd = _ema(c, 12) - _ema(c, 26)
    f5["hist"] = macd - _ema(macd, 9)
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    up, dn = h.diff(), -l.diff()
    pdm, mdm = np.where((up > dn) & (up > 0), up, 0.0), np.where((dn > up) & (dn > 0), dn, 0.0)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean()
    pdi = 100 * pd.Series(pdm, index=f5.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    mdi = 100 * pd.Series(mdm, index=f5.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    f5["adx"] = (100 * (pdi - mdi).abs() / (pdi + mdi)).ewm(alpha=1 / 14, adjust=False).mean()
    dl = c.diff()
    rsi_up, rsi_dn = dl.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean(), (-dl.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    f5["rsi"] = 100 - 100 / (1 + rsi_up / rsi_dn)
    mid, sd = c.rolling(20).mean(), c.rolling(20).std(ddof=0)
    f5["bbu"], f5["bbl"] = mid + 2 * sd, mid - 2 * sd
    atr20 = tr.rolling(20).mean()
    f5["kcu"], f5["kcl"] = _ema(c, 20) + 1.5 * atr20, _ema(c, 20) - 1.5 * atr20
    f5["squeeze"] = (f5["bbu"] < f5["kcu"]) & (f5["bbl"] > f5["kcl"])
    f15["sma20"] = f15["Close"].rolling(20).mean()
    f15["slope"] = f15["sma20"] - f15["sma20"].shift(3)
    tp = (bars["High"] + bars["Low"] + bars["Close"]) / 3
    vw = tp.groupby(bars.index.date).expanding().mean().droplevel(0)
    return f5, f15, vw


def spread_val(day, spot, when, k, call):
    return R.value(day, spot, when, k[0], k[1], call)


def run_day(day, f5, f15, vw, which: str, invert: bool) -> list:
    """Entries/exits evaluated on completed 5-minute bars; entry at the NEXT minute's open."""
    d = day.d
    s5 = f5[f5["end"].map(lambda x: x.date()) == d]
    if s5.empty:
        return []
    ends = {e: i for i, (e, _) in enumerate(s5.iterrows())}
    tmap = {t.replace(tzinfo=None): i for i, t in enumerate(day.t)}
    trades, pos = [], None
    orh = orl = None
    done_orb = False
    sq_seen = False

    def mark(i, spot, k, call):
        when = day.t[i] + timedelta(seconds=59)
        return spread_val(day, spot, when, k, call), when

    def close(i, v, when, why):
        nonlocal pos
        px = max(v - HALF, 0.0)
        pnl = sum(((px if leg["x"] is None else leg["x"]) - pos["fill"] - 2 * FEES) * 100 * leg["w"] for leg in pos["legs"])
        trades.append(dict(day=d, t=pos["t"], call=pos["call"], pnl=pnl, why=why, held=(when - pos["t"]).total_seconds() / 60))
        pos = None

    for i, t0 in enumerate(day.t):
        now = t0.replace(tzinfo=None)
        tt = t0.time()
        bar_end = (t0 + timedelta(minutes=1)).replace(tzinfo=None)
        row = None
        # a completed 5-minute bar ends at this minute's close
        k5 = s5.index[s5["end"].map(lambda x: x.replace(tzinfo=None)) == bar_end]
        if len(k5):
            row = s5.loc[k5[0]]
        # --- manage
        if pos is not None:
            call = pos["call"]
            v, when = mark(i, day.c[i], pos["k"], call)
            ret = (v - pos["entry_v"]) / pos["entry_v"] * 100
            pos["peak"] = max(pos["peak"], ret)
            held = (when - pos["t"]).total_seconds() / 60
            why = None
            if tt >= FORCE:
                why = "FORCE"
            elif which == "rider" and ret <= STOP_PCT:
                why = "STOP"
            elif which == "rider" and held >= TIME_MIN and pos["peak"] < TIME_MOVE:
                why = "TIME"
            elif which == "orb":
                lo_hi = orl if call else orh
                if (call and day.c[i] < lo_hi) or (not call and day.c[i] > lo_hi):
                    why = "STOP"
                elif not pos["half"] and ((day.c[i] - pos["spot0"]) * (1 if call else -1)) >= 1.5 * pos["R"]:
                    # scale out half at 1.5R
                    pos["legs"][0]["x"] = max(v - HALF, 0.0)
                    pos["half"] = True
            if why is None and row is not None:
                c5 = float(row["Close"]); e9 = float(row["ema9"])
                if which in ("rider", "orb") and ((c5 < e9) if call else (c5 > e9)) and (which == "rider" or pos["half"]):
                    why = "EMA9"
                elif which == "squeeze":
                    vwp = float(vw.loc[t0]) if t0 in vw.index else None
                    if vwp is not None and ((c5 < vwp) if call else (c5 > vwp)):
                        why = "VWAP"
            if why:
                close(i, v, when, why)
            if why is None or pos is not None:
                continue
        # --- entry (decided on the completed bar, filled next minute -> use this bar's data, next open)
        if pos is not None or row is None or i + 1 >= len(day.t):
            continue
        nt = day.t[i + 1].time()
        if nt > LAST_ENTRY:
            continue
        sig = None
        c5, e9, s20 = float(row["Close"]), float(row["ema9"]), float(row["sma20"])
        vwp = float(vw.loc[t0]) if t0 in vw.index else float("nan")
        adx = float(row["adx"]) if not np.isnan(row["adx"]) else 0.0
        in_chop = CHOP[0] <= nt <= CHOP[1]
        if which == "rider" and dtime(10, 0) <= nt:
            if in_chop and adx <= 30:
                continue
            f = f15[f15["end"].map(lambda x: x.replace(tzinfo=None)) <= bar_end]
            if len(f) < 2 or np.isnan(f["slope"].iloc[-1]):
                continue
            slope = float(f["slope"].iloc[-1])
            prev = s5.iloc[max(0, ends[row["end"]] - 1)] if row["end"] in ends else None
            mom = (float(row["hist"]) > 0 and float(row["hist"]) > float(prev["hist"])) or adx > 25
            lo, hi = float(row["Low"]), float(row["High"])
            zone_lo, zone_hi = min(e9, s20), max(e9, s20)
            if slope > 0 and c5 > vwp and e9 > s20 and lo <= zone_hi * 1.0003 and c5 > e9 and c5 > float(row["Open"]) and mom:
                sig = "C"
            elif slope < 0 and c5 < vwp and e9 < s20 and hi >= zone_lo * 0.9997 and c5 < e9 and c5 < float(row["Open"]) and mom:
                sig = "P"
        elif which == "orb" and not done_orb and dtime(9, 35) <= nt <= dtime(10, 45):
            first = s5[s5["end"].map(lambda x: x.replace(tzinfo=None).time()) <= dtime(9, 45)]
            if len(first) < 3:
                continue
            orh, orl = float(first["High"].max()), float(first["Low"].min())
            if bar_end.time() > dtime(9, 45):
                if c5 > orh and c5 > vwp:
                    sig = "C"
                elif c5 < orl and c5 < vwp:
                    sig = "P"
        elif which == "squeeze" and dtime(10, 30) <= nt:
            if in_chop and adx <= 30:
                continue
            idx = ends.get(row["end"])
            if idx is not None and idx >= 3:
                recent = s5.iloc[max(0, idx - 6):idx]
                sq = bool(recent["squeeze"].any()) and float(recent["Close"].iloc[-1]) <= max(vwp, 0) * 1.002
                if sq and c5 > vwp and c5 > float(row["bbu"]) and 55 < float(row["rsi"]) < 75:
                    sig = "C"
                elif sq and c5 < vwp and c5 < float(row["bbl"]) and 25 < float(row["rsi"]) < 45:
                    sig = "P"
        if not sig:
            continue
        call = (sig == "C") != invert
        if which == "orb":
            done_orb = True
        spot = float(day.o[i + 1])
        k = R.strikes(spot, call, R.Cfg(width=WIDTH))
        when = day.t[i + 1] + timedelta(seconds=6)
        ev = spread_val(day, spot, when, k, call)
        if ev <= 0.05:
            continue
        R_ = max(orh - orl, 0.01) if which == "orb" else 0.0
        legs = [dict(w=0.5, x=None), dict(w=0.5, x=None)] if which == "orb" else [dict(w=1.0, x=None)]
        pos = dict(call=call, k=k, entry_v=ev, fill=ev + HALF, t=when, peak=0.0, half=False, spot0=spot, R=R_, legs=legs)
    if pos is not None:
        v, when = mark(len(day.t) - 1, day.c[-1], pos["k"], pos["call"])
        close(len(day.t) - 1, v, when, "EOD")
    return trades


def summarize(tr, days):
    if not tr:
        return "no trades"
    p = np.array([t["pnl"] for t in tr])
    by = {}
    for t in tr:
        by[t["day"]] = by.get(t["day"], 0.0) + t["pnl"]
    n = len(days)
    h = n // 2
    cut = days[h].d
    a = sum(t["pnl"] for t in tr if t["day"] < cut) / max(h, 1)
    b = sum(t["pnl"] for t in tr if t["day"] >= cut) / max(n - h, 1)
    return (f"n={len(tr):3d}  $/trade {p.mean():+6.2f}  $/day {p.sum() / n:+6.2f}  win {100 * (p > 0).mean():3.0f}%  "
            f"worst day {min(by.values()):+7.1f}  halves {a:+6.2f}/{b:+6.2f}")


def main():
    bars = R.load_bars()
    days = R.prep(bars, R.load_vix(sorted(set(bars.index.date))))
    f5, f15, vw = indicators(bars)
    print(f"{len(days)} sessions {days[0].d}..{days[-1].d}; fills=cost; width {WIDTH:g}; VWAP = typical-price proxy")
    for which in ("rider", "orb", "squeeze"):
        for inv in (False, True):
            tr = []
            for dy in days:
                tr += run_day(dy, f5, f15, vw, which, inv)
            print(f"{which:8s} {'INVERTED' if inv else 'as pasted'}  {summarize(tr, days)}")
            if not inv:
                r = {}
                for t in tr:
                    r.setdefault(t["why"], [0, 0.0]); r[t["why"]][0] += 1; r[t["why"]][1] += t["pnl"]
                print("           exits " + "  ".join(f"{k} {v[0]} ({v[1]:+.0f})" for k, v in sorted(r.items())))


if __name__ == "__main__":
    main()
