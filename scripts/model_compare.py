"""Three pasted models (ATR-ORB, ADX trend pullback, VWAP 2SD fade) on the same 60 sessions, each against its inverse.

Pricing is the strategy_sweep one (Black-Scholes, vol = k x prior VIX with k calibrated to the recorded quotes, half-spread
charged on entry and exit). 1-lot debit vertical, ATM long strike, width 3 (2 if ATR_10 >= 9). Exits are checked at 5-minute
closes. INVERSE = the opposite spread opened on the same bar and managed with the mirrored rule (same stop/target distances
in points), so edge = model minus the inverse is not a coin-flip artefact. Report: $/day, win%, edge/trade vs inverse and
its t-stat, both halves, and the daily-P&L correlation between models.

    python scripts/model_compare.py
"""
from __future__ import annotations

import math
import os
import sys
from datetime import time as dtime

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import strategy_sweep as S  # noqa: E402

HS_BY_W = {2: 0.025, 3: 0.03}


def add_indicators(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    c, h, l = d["Close"], d["High"], d["Low"]
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    up, dn = h.diff(), -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = 1 / 14
    atr = tr.ewm(alpha=a, adjust=False).mean()
    pdi = 100 * pd.Series(pdm, d.index).ewm(alpha=a, adjust=False).mean() / atr
    mdi = 100 * pd.Series(mdm, d.index).ewm(alpha=a, adjust=False).mean() / atr
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    d["adx"] = dx.ewm(alpha=a, adjust=False).mean()
    dl = c.diff()
    u2, d2 = dl.clip(lower=0).ewm(alpha=0.5, adjust=False).mean(), (-dl.clip(upper=0)).ewm(alpha=0.5, adjust=False).mean()
    d["rsi2"] = 100 - 100 / (1 + u2 / d2.replace(0, np.nan))
    tp = (h + l + c) / 3
    day = pd.Series(d.index.date, d.index)
    cv = d["Volume"].groupby(day).cumsum().replace(0, np.nan)
    vw = (tp * d["Volume"]).groupby(day).cumsum() / cv
    var = ((tp * tp * d["Volume"]).groupby(day).cumsum() / cv - vw * vw).clip(lower=0)
    d["vwap"], d["vsd"] = vw, np.sqrt(var)
    # 15-minute 20 SMA from COMPLETED 15m bars only (value known at bar end)
    mins = (d.index.hour * 60 + d.index.minute - 570) // 15
    key = pd.Series(list(zip(d.index.date, mins)), d.index)
    last = c.groupby(key.values).last()
    done = [pd.Timestamp(day_).tz_localize(d.index.tz) + pd.Timedelta(minutes=570 + 15 * (m + 1)) for day_, m in last.index]
    s15 = pd.Series(last.values, index=pd.DatetimeIndex(done)).sort_index()
    sma15 = s15.rolling(20).mean()
    close_t = d.index + pd.Timedelta(minutes=5)
    pos = sma15.index.searchsorted(close_t, side="right") - 1
    cur = np.where(pos >= 0, sma15.values[np.clip(pos, 0, None)], np.nan)
    prv = np.where(pos >= 1, sma15.values[np.clip(pos - 1, 0, None)], np.nan)
    d["sma15"], d["sma15_prev"] = cur, prv
    return d


def _streak(c: list) -> int:
    """+3 if the last three daily closes each rose, -3 if each fell, else 0 (needs four closes)."""
    if len(c) < 4:
        return 0
    d = [c[i + 1] - c[i] for i in range(3)]
    return 3 if all(x > 0 for x in d) else -3 if all(x < 0 for x in d) else 0


PM: dict = {}


def load_premarket() -> dict:
    import yfinance as yf
    x = yf.Ticker("QQQ").history(period="60d", interval="5m", prepost=True)
    x = x[(x.index.time >= dtime(4, 0)) & (x.index.time < dtime(9, 30))]
    return {dy: (g.High.max(), g.Low.min()) for dy, g in x.groupby(x.index.date)}


def daily_table(d: pd.DataFrame, days) -> dict:
    rows = {}
    for dy in days:
        g = d[d.index.date == dy]
        rows[dy] = dict(high=g.High.max(), low=g.Low.min(), close=g.Close.iloc[-1])
    out, trs = {}, []
    for k, dy in enumerate(days):
        if k:
            p = rows[days[k - 1]]
            trs.append(max(rows[dy]["high"] - rows[dy]["low"], abs(rows[dy]["high"] - p["close"]), abs(rows[dy]["low"] - p["close"])))
        # info known BEFORE day dy: ATR over the 10 days up to the prior day, and the prior day's range
        if k >= 11:
            out[dy] = dict(atr=float(np.mean(trs[k - 11:k - 1])), prange=rows[days[k - 1]]["high"] - rows[days[k - 1]]["low"],
                           phigh=rows[days[k - 1]]["high"], plow=rows[days[k - 1]]["low"],
                           h5=max(rows[x]["high"] for x in days[k - 5:k]), l5=min(rows[x]["low"] for x in days[k - 5:k]),
                           h10=max(rows[x]["high"] for x in days[k - 10:k]), l10=min(rows[x]["low"] for x in days[k - 10:k]),
                           streak=_streak([rows[x]["close"] for x in days[k - 4:k]]),
                           cloc=(rows[days[k - 1]]["close"] - rows[days[k - 1]]["low"])
                           / max(rows[days[k - 1]]["high"] - rows[days[k - 1]]["low"], 1e-9))
    return out


def trade(g, i, d, vixv, W, R, tp=None, be=None, scale=None, trail=None, tstop=None):
    """d=+1 call / -1 put. R = stop distance in underlying points. tp = target distance (None = none). be = move stop to
    breakeven once +be points. scale=(pts, frac): sell frac at +pts. trail(g, j, d) -> True exits the rest on that close.
    tstop = bars. Returns (pnl $ per contract, exit bar) or None."""
    S0, ts0 = g.Close.iloc[i], g.index[i]
    hs = HS_BY_W[W]
    sig = S.K_VOL * (vixv or 20.0) / 100
    K1 = round(S0)
    K2 = K1 + d * W
    call = d > 0
    entry = S.spread_mid(S0, K1, K2, ts0, sig, call) + hs
    if entry < 0.2:
        return None
    stop, banked, left = -R, 0.0, 1.0
    for j in range(i + 1, len(g)):
        ts, px = g.index[j], g.Close.iloc[j]
        m = d * (px - S0)
        bid = max(S.spread_mid(px, K1, K2, ts, sig, call) - hs, 0.0)
        val = (bid - entry) * 100
        if scale and left == 1.0 and m >= scale[0]:
            banked += scale[1] * val
            left -= scale[1]
        if be is not None and m >= be:
            stop = max(stop, 0.0)
        done = m <= stop or (tp is not None and m >= tp) or ts.time() >= dtime(15, 45) or j == len(g) - 1
        done = done or (tstop is not None and j - i >= tstop) or (trail is not None and left < 1.0 and trail(g, j, d))
        if done:
            return banked + left * val, j
    return None


# ---- the three models: day -> list of (bar index, direction, kwargs for trade) --------------------------------------
def width_for(atr):
    return 2 if atr >= 9.0 else 3


def model1(g, info):
    atr, pr = info["atr"], info["prange"]
    orh, orl = g.High.iloc[:3].max(), g.Low.iloc[:3].min()
    orw = orh - orl
    if not (pr < 1.0 * atr and 0.20 * atr <= orw <= 0.55 * atr):
        return []
    for i in range(3, len(g)):
        if g.index[i].time() > dtime(10, 30):
            break
        c = g.Close.iloc[i]
        if c > orh or c < orl:
            dr = 1 if c > orh else -1
            R = c - orl if dr > 0 else orh - c
            if R <= 0:
                return []
            return [(i, dr, dict(R=R, tp=1.5 * R, be=0.75 * R))]
    return []


def model2(g, info):
    atr, out, last = info["atr"], [], -99
    for i in range(22, len(g)):
        t = g.index[i].time()
        if not (dtime(10, 0) <= t <= dtime(14, 30)) or len(out) >= 2 or i - last < 3:
            continue
        r = g.iloc[i]
        if not (r.adx > 25) or np.isnan(r.sma15) or np.isnan(r.sma15_prev):
            continue
        near = 0.10 * atr
        lo3, hi3 = g.Low.iloc[i - 2:i + 1].min(), g.High.iloc[i - 2:i + 1].max()
        if r.sma15 > r.sma15_prev and r.Close > r.vwap and r.ema9 > r.sma20 and lo3 <= r.ema9 + near and r.Close > r.Open and r.Close > r.ema9:
            R = r.Close - lo3
            dr = 1
        elif r.sma15 < r.sma15_prev and r.Close < r.vwap and r.ema9 < r.sma20 and hi3 >= r.ema9 - near and r.Close < r.Open and r.Close < r.ema9:
            R = hi3 - r.Close
            dr = -1
        else:
            continue
        if R <= 0.05:
            continue
        last = i
        out.append((i, dr, dict(R=R, scale=(1.5 * R, 0.5), trail=lambda gg, j, dd: dd * (gg.Close.iloc[j] - gg["sma20"].iloc[j]) < 0)))
    return out


def model3(g, info, gate=True, adx=22):
    atr = info["atr"]
    orw = g.High.iloc[:3].max() - g.Low.iloc[:3].min()
    if gate and orw <= 0.55 * atr:
        return []
    for i in range(22, len(g)):
        if not (dtime(10, 15) <= g.index[i].time() <= dtime(15, 0)):
            continue
        p, r = g.iloc[i - 1], g.iloc[i]
        if not (r.adx < adx) or np.isnan(p.vsd) or p.vsd <= 0:
            continue
        lo2, hi2 = p.vwap - 2 * p.vsd, p.vwap + 2 * p.vsd
        if p.Low < lo2 and p.rsi2 < 10 and r.Close > lo2:
            dr = 1
            tp, R = (r.vwap - r.vsd) - r.Close, r.Close - (r.vwap - 2.75 * r.vsd)
        elif p.High > hi2 and p.rsi2 > 90 and r.Close < hi2:
            dr = -1
            tp, R = r.Close - (r.vwap + r.vsd), (r.vwap + 2.75 * r.vsd) - r.Close
        else:
            continue
        if tp <= 0.05 or R <= 0.05:
            continue
        return [(i, dr, dict(R=R, tp=tp, tstop=4))]      # one a day; 20-minute time stop
    return []


MODELS = {"1 ATR-ORB": model1, "2 ADX trend pullback": model2, "3 VWAP 2SD fade": model3,
          "3b no OR-width gate": lambda g, i: model3(g, i, gate=False),
          "3c no gate, ADX<30": lambda g, i: model3(g, i, gate=False, adx=30)}


# ---- round 2 (pre-declared before running; ONE exit config each, no tuning): stop 0.20 ATR, target 0.30 ATR, 60 min, EOD ----
def _std(atr):
    return dict(R=0.20 * atr, tp=0.30 * atr, tstop=12)


def m_inside_day(g, info):
    """Prior day's range < 0.6 ATR (compression), then the first close beyond its high/low, 09:45-14:00, followed."""
    if info["prange"] >= 0.6 * info["atr"]:
        return []
    for i in range(1, len(g)):
        if g.index[i].time() > dtime(14, 0):
            break
        c = g.Close.iloc[i]
        if c > info["phigh"] or c < info["plow"]:
            return [(i, 1 if c > info["phigh"] else -1, _std(info["atr"]))]
    return []


def m_failed_break(g, info):
    """A close beyond the prior day's high/low that the NEXT close takes back inside: fade it (enter on the take-back)."""
    for i in range(2, len(g)):
        if g.index[i].time() > dtime(14, 30):
            break
        a, b = g.Close.iloc[i - 1], g.Close.iloc[i]
        if a > info["phigh"] and b <= info["phigh"]:
            return [(i, -1, _std(info["atr"]))]
        if a < info["plow"] and b >= info["plow"]:
            return [(i, 1, _std(info["atr"]))]
    return []


def m_volume_spike(g, info):
    """Bar volume >= 3x the mean of the prior 10 bars and a close in the top/bottom quarter of its range: follow. Max 2 a day."""
    out, last = [], -99
    for i in range(10, len(g)):
        if not (dtime(10, 0) <= g.index[i].time() <= dtime(15, 0)) or len(out) >= 2 or i - last < 6:
            continue
        r = g.iloc[i]
        rng = r.High - r.Low
        if rng <= 0 or r.Volume < 3 * g.Volume.iloc[i - 10:i].mean():
            continue
        pos = (r.Close - r.Low) / rng
        if pos >= 0.75:
            out.append((i, 1, _std(info["atr"]))); last = i
        elif pos <= 0.25:
            out.append((i, -1, _std(info["atr"]))); last = i
    return out


def m_lunch_break(g, info):
    """11:30-13:00 range narrower than 0.25 ATR, then the first close beyond it 13:00-14:30, followed."""
    lunch = g[(g.index.time >= dtime(11, 30)) & (g.index.time < dtime(13, 0))]
    if len(lunch) < 15 or lunch.High.max() - lunch.Low.min() >= 0.25 * info["atr"]:
        return []
    hi, lo = lunch.High.max(), lunch.Low.min()
    for i in range(len(g)):
        t = g.index[i].time()
        if t < dtime(13, 0):
            continue
        if t > dtime(14, 30):
            break
        c = g.Close.iloc[i]
        if c > hi or c < lo:
            return [(i, 1 if c > hi else -1, _std(info["atr"]))]
    return []


def m_vwap_reclaim(g, info):
    """12+ consecutive closes on one side of VWAP, then a close back across it: follow the reclaim. 10:30-15:00, once a day."""
    run, side = 0, 0
    for i in range(1, len(g)):
        c, v = g.Close.iloc[i], g["vwap"].iloc[i]
        s = 1 if c > v else -1
        if side and s != side and run >= 12 and dtime(10, 30) <= g.index[i].time() <= dtime(15, 0):
            return [(i, s, _std(info["atr"]))]
        run = run + 1 if s == side else 1
        side = s
    return []


def m_null(g, info):
    """Coin flip at 10:00 with the same exit: what noise looks like in this machinery."""
    rs = np.random.default_rng(int(g.index[0].strftime("%Y%m%d")))
    return [(6, 1 if rs.random() < 0.5 else -1, _std(info["atr"]))]


ROUND2 = {"4 inside-day PD break": m_inside_day, "5 failed PD break (fade)": m_failed_break,
          "6 volume spike (follow)": m_volume_spike, "7 lunch-range break": m_lunch_break,
          "8 VWAP reclaim after 1h": m_vwap_reclaim, "0 coin-flip null": m_null}


# ---- round 3 (pre-declared 2026-12-13, one exit each, no tuning). Same _std exit unless the name says otherwise ----------
def _break(g, info, hi, lo, start=dtime(9, 45), end=dtime(14, 0), kw=None):
    for i in range(1, len(g)):
        t = g.index[i].time()
        if t < start:
            continue
        if t > end:
            break
        c = g.Close.iloc[i]
        if c > hi or c < lo:
            return [(i, 1 if c > hi else -1, kw or _std(info["atr"]))]
    return []


def m_break5(g, info):
    return _break(g, info, info["h5"], info["l5"])


def m_break10(g, info):
    return _break(g, info, info["h10"], info["l10"])


def m_premarket(g, info):
    pm = PM.get(g.index[0].date())
    return _break(g, info, pm[0], pm[1]) if pm else []


def m_squeeze(g, info):
    """Last 12 bars (1h) span < 0.15 ATR, then the first close beyond that span, 10:30-14:30, followed. Once a day."""
    for i in range(12, len(g)):
        t = g.index[i].time()
        if t < dtime(10, 30):
            continue
        if t > dtime(14, 30):
            break
        hi, lo = g.High.iloc[i - 12:i].max(), g.Low.iloc[i - 12:i].min()
        if hi - lo < 0.15 * info["atr"] and (g.Close.iloc[i] > hi or g.Close.iloc[i] < lo):
            return [(i, 1 if g.Close.iloc[i] > hi else -1, _std(info["atr"]))]
    return []


def m_streak(g, info):
    """Three straight daily closes down -> call at 10:00; three up -> put (mean reversion). Inverse column = follow."""
    return [(6, 1 if info["streak"] < 0 else -1, _std(info["atr"]))] if info["streak"] else []


def m_closeloc(g, info):
    """Prior close in the top fifth of its range -> call at 10:00; bottom fifth -> put (follow)."""
    if info["cloc"] >= 0.8:
        return [(6, 1, _std(info["atr"]))]
    if info["cloc"] <= 0.2:
        return [(6, -1, _std(info["atr"]))]
    return []


def m_pdhl_std(g, info):
    return _break(g, info, info["phigh"], info["plow"])


def m_pdhl_trail(g, info):
    kw = dict(R=0.20 * info["atr"], scale=(0.30 * info["atr"], 0.5), be=0.30 * info["atr"],
              trail=lambda gg, j, dd: dd * (gg.Close.iloc[j] - gg["ema9"].iloc[j]) < 0)
    return _break(g, info, info["phigh"], info["plow"], kw=kw)


def m_pdhl_hold(g, info):
    return _break(g, info, info["phigh"], info["plow"], kw=dict(R=0.20 * info["atr"]))


ROUND3 = {"9a 5-day high/low break": m_break5, "9b 10-day high/low break": m_break10, "10 pre-market range break": m_premarket,
          "11 1h squeeze break": m_squeeze, "12 3-day streak reversion": m_streak, "13 prior close location": m_closeloc,
          "16 PDHL std exit": m_pdhl_std, "17 PDHL scale+EMA9 trail": m_pdhl_trail, "18 PDHL stop-only to close": m_pdhl_hold}


def run_model(d, days, vix, fn, daily):
    ev = []
    for dy in days:
        if dy not in daily:
            continue
        g = d[d.index.date == dy]
        if len(g) < 30:
            continue
        info = daily[dy]
        W = width_for(info["atr"])
        busy = -1
        for i, dr, kw in fn(g, info):
            if i <= busy:
                continue
            a = trade(g, i, dr, vix.get(dy), W, **kw)
            b = trade(g, i, -dr, vix.get(dy), W, **kw)
            if a is None or b is None:
                continue
            busy = a[1]
            ev.append((dy, a[0], b[0]))
    return ev


def main():
    d, days, vix = S.load()
    S.K_VOL = S.calibrate(vix)
    d = add_indicators(d)
    daily = daily_table(d, days)
    live = [x for x in days if x in daily]
    print(f"{len(days)} sessions, {len(live)} with a 10-day ATR; vol = {S.K_VOL:.2f} x prior VIX; mid +/- half-spread, no fees\n")
    print(f"{'model':24s}   n  $/trade $/day  win%  edge/trade    t   inverse  half1  half2")
    perday = {}
    allm = dict(MODELS)
    allm.update(ROUND2)
    allm.update(ROUND3)
    PM.update(load_premarket())
    for name, fn in allm.items():
        ev = run_model(d, live, vix, fn, daily)
        s = S.score(ev, live)
        if not s:
            print(f"{name:24s}   0 trades")
            continue
        print(f"{name:24s} {s['n']:4d} {s['per']:+7.2f} {s['perday']:+6.2f} {s['win']:4.0f} {s['edge']:+10.2f} {s['t']:+5.1f} "
              f"{s['inv']:+8.2f} {s['h1']:+6.2f} {s['h2']:+6.2f}")
        ser = pd.Series(0.0, index=live)
        for dy, m, _ in ev:
            ser[dy] += m
        perday[name] = ser
    if len(perday) > 1:
        print("\n(rounds 2 and 3 were pre-declared with one exit each; 3b/3c were post-hoc. About 20 tests: a single |t| needs ~3.0 to mean anything after correction.)")
        print("daily P&L correlation:")
        print(pd.DataFrame(perday).corr().round(2).to_string())


if __name__ == "__main__":
    main()
