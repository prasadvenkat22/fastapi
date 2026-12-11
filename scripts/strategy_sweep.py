"""Broad strategy sweep on 60 sessions of 5-minute QQQ bars, every rule scored against its own coin-flip control.

For each signal the SAME entry bar is priced on both sides (call spread and put spread, width 2, ATM long strike, same
exit rule). The strategy takes one side; the control is the average of the two (a random side) and the inverse is the
other. EDGE = strategy minus control per trade, with a t-statistic. Debit-spread value is Black-Scholes with vol =
k x prior VIX close, where k is calibrated to the recorded real quotes (quotes.jsonl) when available; every fill
pays the half-spread. Exits are checked at 5-minute closes (stops are softer than live).

    python scripts/strategy_sweep.py
"""
from __future__ import annotations

import math
import os
import sys
from datetime import time as dtime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import replay_band_touch as R  # noqa: E402

HS = 0.025            # half-spread per share on a width-2 vertical (real quotes: median ask-bid ~0.03-0.05)
FEE = 0.0             # per-contract fees ignored (about $1.50 a round trip)
K_VOL = 1.0           # set from the real quotes in calibrate()
WIDTH = 2.0


def N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, T, v, call):
    if T <= 0 or v <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    d1 = (math.log(S / K) + 0.5 * v * v * T) / (v * math.sqrt(T))
    d2 = d1 - v * math.sqrt(T)
    return S * N(d1) - K * N(d2) if call else K * N(-d2) - S * N(-d1)


def tleft(ts):
    close = ts.replace(hour=16, minute=0, second=0, microsecond=0)
    return max((close - ts).total_seconds(), 60) / (365 * 24 * 3600)


def spread_mid(S, K1, K2, ts, sig, call):
    T = tleft(ts)
    return bs(S, K1, T, sig, call) - bs(S, K2, T, sig, call)


def load():
    import yfinance as yf
    d = yf.Ticker("QQQ").history(period="60d", interval="5m", prepost=False)
    d = d[(d.index.time >= dtime(9, 30)) & (d.index.time < dtime(16, 0))].rename(columns=str.title)
    d = d[["Open", "High", "Low", "Close", "Volume"]].copy()
    c = d["Close"]
    d["ema9"] = c.ewm(span=9, adjust=False).mean()
    d["sma20"] = c.rolling(20).mean()
    d["sd20"] = c.rolling(20).std()
    dl = c.diff()
    up, dn = dl.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean(), (-dl.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    d["rsi"] = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    tp = (d["High"] + d["Low"] + d["Close"]) / 3
    d["vwap"] = (tp * d["Volume"]).groupby(d.index.date).cumsum() / d["Volume"].groupby(d.index.date).cumsum().replace(0, np.nan)
    days = sorted(set(d.index.date))
    return d, days, R.load_vix(days)


def calibrate(vix):
    """k = real implied vol / (prior VIX / 100), from the recorded quotes."""
    import json
    p = os.getenv("QUOTES_PATH") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "quotes.jsonl")
    ks = []
    try:
        rows = [json.loads(x) for x in open(p)]
    except OSError:
        return 1.0
    from datetime import datetime
    from zoneinfo import ZoneInfo
    for r in rows[::7]:
        q = r.get("call") or {}
        if "legs" not in q:
            continue
        ts = datetime.fromisoformat(r["t"]).astimezone(ZoneInfo("America/New_York"))
        v0 = vix.get(ts.date())
        if not v0 or ts.hour < 10 or ts.hour > 14:
            continue
        lm = (q["legs"][0] + q["legs"][1]) / 2
        lo, hi = 0.02, 3.0
        for _ in range(40):
            m = (lo + hi) / 2
            if bs(r["spot"], q["long"], tleft(ts), m, True) > lm:
                hi = m
            else:
                lo = m
        ks.append(((lo + hi) / 2) / (v0 / 100))
    return float(np.median(ks)) if ks else 1.0


def simulate(g, i, call, exitmode, vixv):
    """Enter at bar i's close on the given side; return pnl per contract ($) and the exit bar."""
    S0 = g["Close"].iloc[i]
    ts0 = g.index[i]
    sig = K_VOL * (vixv or 20.0) / 100
    K1 = round(S0)
    K2 = K1 + WIDTH if call else K1 - WIDTH
    entry = spread_mid(S0, K1, K2, ts0, sig, call) + HS
    if entry < 0.2:
        return None
    for j in range(i + 1, len(g)):
        ts = g.index[j]
        S = g["Close"].iloc[j]
        mid = spread_mid(S, K1, K2, ts, sig, call)
        bid = max(mid - HS, 0.0)
        last = ts.time() >= dtime(15, 45) or j == len(g) - 1
        kind, arg = exitmode
        if kind == "sltp":
            if bid / entry - 1 <= arg[0] / 100:
                return (bid - entry) * 100 - FEE * 200, j
            if mid / entry - 1 >= arg[1] / 100:
                return (mid - 0.01 - entry) * 100 - FEE * 200, j
        elif kind == "hold" and j - i >= arg:
            return (bid - entry) * 100 - FEE * 200, j
        if last:
            return (bid - entry) * 100 - FEE * 200, j
    return None


# ---- signals: each returns {bar index: +1 call / -1 put} for one day -------------------------------------------------
def _t(g, i):
    return g.index[i].time()


def sig_orb(g, pc, inv=False):
    orh, orl = g.High.iloc[:3].max(), g.Low.iloc[:3].min()
    for i in range(3, len(g)):
        if _t(g, i) > dtime(10, 45):
            break
        c = g.Close.iloc[i]
        if c > orh or c < orl:
            return {i: (1 if c > orh else -1)}
    return {}


def sig_cross(fa, fb):
    def f(g, pc):
        out = {}
        a, b = g[fa], g[fb]
        for i in range(21, len(g)):
            if not (dtime(10, 0) <= _t(g, i) <= dtime(15, 0)):
                continue
            if a.iloc[i - 1] <= b.iloc[i - 1] and a.iloc[i] > b.iloc[i]:
                out[i] = 1
            elif a.iloc[i - 1] >= b.iloc[i - 1] and a.iloc[i] < b.iloc[i]:
                out[i] = -1
        return out
    return f


def sig_vwap_cross(g, pc):
    out = {}
    for i in range(2, len(g)):
        if not (dtime(10, 0) <= _t(g, i) <= dtime(15, 0)):
            continue
        c0, c1, v0, v1 = g.Close.iloc[i - 1], g.Close.iloc[i], g["vwap"].iloc[i - 1], g["vwap"].iloc[i]
        if c0 <= v0 and c1 > v1:
            out[i] = 1
        elif c0 >= v0 and c1 < v1:
            out[i] = -1
    return out


def sig_vwap_stretch(thr):
    def f(g, pc):
        out = {}
        last = -99
        for i in range(6, len(g)):
            if not (dtime(10, 15) <= _t(g, i) <= dtime(14, 45)) or i - last < 6:
                continue
            dist = (g.Close.iloc[i] - g["vwap"].iloc[i]) / g["vwap"].iloc[i] * 100
            if dist <= -thr:
                out[i] = 1; last = i          # stretched below VWAP: call (mean reversion)
            elif dist >= thr:
                out[i] = -1; last = i
        return out
    return f


def sig_bb(mult, go):
    def f(g, pc):
        out = {}
        last = -99
        for i in range(21, len(g)):
            if not (dtime(10, 15) <= _t(g, i) <= dtime(14, 45)) or i - last < 6:
                continue
            c, m, s = g.Close.iloc[i], g["sma20"].iloc[i], g["sd20"].iloc[i]
            if c > m + mult * s:
                out[i] = 1 if go else -1; last = i
            elif c < m - mult * s:
                out[i] = -1 if go else 1; last = i
        return out
    return f


def sig_rsi(lo, hi, go):
    def f(g, pc):
        out = {}
        last = -99
        for i in range(15, len(g)):
            if not (dtime(10, 15) <= _t(g, i) <= dtime(14, 45)) or i - last < 6:
                continue
            r = g["rsi"].iloc[i]
            if r <= lo:
                out[i] = -1 if go else 1; last = i
            elif r >= hi:
                out[i] = 1 if go else -1; last = i
        return out
    return f


def sig_gap(go, thr=0.25):
    def f(g, pc):
        if pc is None:
            return {}
        gap = (g.Open.iloc[0] - pc["close"]) / pc["close"] * 100
        if abs(gap) < thr:
            return {}
        s = 1 if gap > 0 else -1
        return {1: s if go else -s}
    return f


def sig_prior_day(go):
    def f(g, pc):
        if pc is None:
            return {}
        s = 1 if pc["close"] > pc["open"] else -1
        return {1: s if go else -s}
    return f


def sig_first30(go, thr=0.25):
    def f(g, pc):
        mv = (g.Close.iloc[5] - g.Open.iloc[0]) / g.Open.iloc[0] * 100
        if abs(mv) < thr:
            return {}
        s = 1 if mv > 0 else -1
        return {5: s if go else -s}
    return f


def sig_last_hour(go, thr=0.4):
    def f(g, pc):
        idx = [i for i in range(len(g)) if _t(g, i) == dtime(14, 55)]
        if not idx:
            return {}
        i = idx[0]
        mv = (g.Close.iloc[i] - g.Open.iloc[0]) / g.Open.iloc[0] * 100
        if abs(mv) < thr:
            return {}
        s = 1 if mv > 0 else -1
        return {i: s if go else -s}
    return f


def sig_pdhl(go):
    def f(g, pc):
        if pc is None:
            return {}
        for i in range(1, len(g)):
            if _t(g, i) > dtime(14, 0):
                break
            c = g.Close.iloc[i]
            if c > pc["high"]:
                return {i: 1 if go else -1}
            if c < pc["low"]:
                return {i: -1 if go else 1}
        return {}
    return f


def sig_ema_pullback(g, pc):
    """Trend (ema9 > sma20) and a close back above ema9 after dipping under it: call; mirror for puts."""
    out = {}
    last = -99
    for i in range(22, len(g)):
        if not (dtime(10, 15) <= _t(g, i) <= dtime(14, 45)) or i - last < 6:
            continue
        e, s = g["ema9"], g["sma20"]
        if e.iloc[i] > s.iloc[i] and g.Close.iloc[i - 1] < e.iloc[i - 1] and g.Close.iloc[i] > e.iloc[i]:
            out[i] = 1; last = i
        elif e.iloc[i] < s.iloc[i] and g.Close.iloc[i - 1] > e.iloc[i - 1] and g.Close.iloc[i] < e.iloc[i]:
            out[i] = -1; last = i
    return out


def sig_time_random(g, pc):
    rs = np.random.default_rng(int(g.index[0].strftime("%Y%m%d")))
    return {6: 1 if rs.random() < 0.5 else -1}      # 10:00, a coin flip (the null)


STRATS = {
    "ORB 15m breakout": sig_orb,
    "EMA9/SMA20 cross": sig_cross("ema9", "sma20"),
    "EMA pullback in trend": sig_ema_pullback,
    "VWAP cross (follow)": sig_vwap_cross,
    "VWAP stretch 0.20% (fade)": sig_vwap_stretch(0.20),
    "VWAP stretch 0.35% (fade)": sig_vwap_stretch(0.35),
    "Bollinger 2sd touch (revert)": sig_bb(2.0, False),
    "Bollinger 2sd break (go)": sig_bb(2.0, True),
    "RSI 25/75 (revert)": sig_rsi(25, 75, False),
    "RSI 25/75 (go)": sig_rsi(25, 75, True),
    "Gap go (>0.25%)": sig_gap(True),
    "Gap fade (>0.25%)": sig_gap(False),
    "Prior-day direction (go)": sig_prior_day(True),
    "Prior-day direction (fade)": sig_prior_day(False),
    "First 30m go": sig_first30(True),
    "First 30m fade": sig_first30(False),
    "Last hour go": sig_last_hour(True),
    "Last hour fade": sig_last_hour(False),
    "Prior-day high/low break (go)": sig_pdhl(True),
    "Prior-day high/low break (fade)": sig_pdhl(False),
    "Coin flip at 10:00 (null)": sig_time_random,
}
EXITS = {
    "SL-35/TP+40": ("sltp", (-35, 40)),
    "hold 30m": ("hold", 6),
    "hold 60m": ("hold", 12),
    "to 15:45": ("sltp", (-100, 1e9)),
}


def events(d, days, vix, strat, exitmode):
    out = []
    daily = {}
    for dy in days:
        g = d[d.index.date == dy]
        daily[dy] = {"open": g.Open.iloc[0], "close": g.Close.iloc[-1], "high": g.High.max(), "low": g.Low.min()}
    for k, dy in enumerate(days):
        g = d[d.index.date == dy]
        if len(g) < 30:
            continue
        pc = daily[days[k - 1]] if k else None
        sigs = STRATS[strat](g, pc)
        busy = -1
        for i in sorted(sigs):
            if i <= busy:
                continue
            c = simulate(g, i, sigs[i] > 0, exitmode, vix.get(dy))
            o = simulate(g, i, sigs[i] < 0, exitmode, vix.get(dy))
            if c is None or o is None:
                continue
            busy = c[1]
            out.append((dy, c[0], o[0]))
    return out


def score(ev, days):
    if not ev:
        return None
    mine = np.array([e[1] for e in ev]); oth = np.array([e[2] for e in ev])
    ctrl = (mine + oth) / 2
    diff = mine - ctrl                                 # = (mine - other) / 2
    t = diff.mean() / (diff.std(ddof=1) / math.sqrt(len(diff))) if len(diff) > 2 and diff.std(ddof=1) > 0 else 0.0
    n = len(days); cut = days[n // 2]
    h1 = sum(e[1] for e in ev if e[0] < cut) / (n // 2)
    h2 = sum(e[1] for e in ev if e[0] >= cut) / (n - n // 2)
    return dict(n=len(ev), per=mine.mean(), perday=mine.sum() / n, win=(mine > 0).mean() * 100, ctrl=ctrl.mean(),
                edge=diff.mean(), t=t, inv=oth.mean(), h1=h1, h2=h2)


def main():
    global K_VOL
    d, days, vix = load()
    K_VOL = calibrate(vix)
    print(f"{len(days)} sessions {days[0]}..{days[-1]}; vol = {K_VOL:.2f} x prior VIX (calibrated to real quotes); "
          f"half-spread ${HS}; width {WIDTH:.0f}\n")
    rows = []
    for sname in STRATS:
        for ename, em in EXITS.items():
            s = score(events(d, days, vix, sname, em), days)
            if s:
                rows.append((sname, ename, s))
    print(f"{'strategy':34s} {'exit':12s}   n  $/trade $/day  win%  ctrl   edge    t   inverse  half1  half2")
    for sname, ename, s in sorted(rows, key=lambda r: -r[2]["perday"]):
        print(f"{sname:34s} {ename:12s} {s['n']:4d} {s['per']:+7.2f} {s['perday']:+6.2f} {s['win']:4.0f} {s['ctrl']:+6.2f} "
              f"{s['edge']:+6.2f} {s['t']:+5.1f} {s['inv']:+7.2f} {s['h1']:+6.2f} {s['h2']:+6.2f}")
    sig = [r for r in rows if abs(r[2]["t"]) >= 2]
    pos = [r for r in rows if r[2]["t"] >= 2 and r[2]["h1"] > 0 and r[2]["h2"] > 0]
    print(f"\n{len(rows)} strategy/exit combos tested. |t| >= 2 on edge vs coin flip: {len(sig)} "
          f"(chance alone gives about {0.05 * len(rows):.0f}). Positive edge, t >= 2, both halves positive: {len(pos)}")
    for r in pos:
        print("   ", r[0], r[1], "t=%+.1f $/day %+.2f" % (r[2]["t"], r[2]["perday"]))


if __name__ == "__main__":
    main()
