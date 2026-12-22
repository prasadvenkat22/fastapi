"""Opening-range-breakout backtest on 60 sessions of 5-minute QQQ bars WITH volume (yfinance), priced like the band replay.

Rules (pasted 2026-12-10): mark the first 5- or 15-minute range; a later 5-minute CLOSE above the range high AND above
the session VWAP (below the low and VWAP for a put) with volume >= mult x the prior-20-bar average; entry at the next
bar's open; one trade a day, entries until 10:45. Spread: 1 contract ATM debit vertical, width 2, chain_pricer values,
mid -/+ 0.01 and fees. Stops/targets are tested as a small FIXED grid, ranked on the first half of the sessions and
checked on the second. 5-minute bars: a stop level touched inside a bar is filled at the level (gap = the open).

    python scripts/replay_orb.py
"""
from __future__ import annotations

import itertools
import os
import sys
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import replay_band_touch as R  # noqa: E402

HALF, FEES, WIDTH = 0.01, R.FEES, 2.0
ENTRY_END, FORCE = dtime(10, 45), dtime(15, 45)


@dataclass(frozen=True)
class Cfg:
    rng: int = 15            # opening range minutes: 5 or 15
    vol: float = 0.0         # breakout volume / prior-20-bar average, 0 = off
    stop: str = "opp"        # opp = other side of the range, mid = range midpoint, opt = option -opt_pct
    opt_pct: float = 25.0
    scale: str = "half15"    # half15 = half at 1.5R then trail, full1 = all at 1R, trail = EMA9 trail only
    tstop: int = 0           # minutes: leave if not at +0.5R by then (0 = off)
    invert: bool = False
    entry_end: str = "10:45"
    cap_pct: float = 0.0     # opening range wider than this % of price: "skip" the day or "mid" = use the midpoint stop
    cap_mode: str = "skip"
    atr_mult: float = 0.0    # skip when the opening range >= atr_mult x the 14-day daily ATR (0 = off)
    gap_max: float = 0.0     # skip when the overnight gap exceeds this % (0 = off)
    size_risk: float = 0.0   # max $ risk per trade at the stop; contracts = size_risk / option risk at the stop
    size_mode: str = "scale" # scale = fractional (hypothetical normalisation), skip = whole contracts only, skip when < 1
    regime: str = ""         # prior_atr = prior-day range < 10-day ATR; vix_sma = VIX above its 10-day SMA; either = one of them
    or_lo: float = 0.0       # trade the breakout only when OR width / daily ATR14 is within [or_lo, or_hi] (0 = off)
    or_hi: float = 0.0
    fade_above: float = 0.0  # when OR width / ATR14 exceeds this, trade the OPPOSITE side instead (paper test); between or_hi and this: skip
    stag_min: int = 0        # exit at the bar close if still negative (option below entry) after this many minutes (0 = off)
    confirm_close: bool = False  # stop only when a 5-minute bar CLOSES beyond the range midpoint (no wick stop)
    width: float = 2.0       # spread width in dollars
    cut: str = ""            # dynamic cut from entry: "vwap" / "ema9" / "sma20" = exit when a 5-minute close crosses it against us
    macro_skip: bool = False # skip FOMC and scheduled-release days in the repo's macro calendar
    rand_seed: int = 0       # >0: trade a RANDOM option side (seeded per day) at the same signal times (null for a search)
    vws_bars: int = 0        # VWAP slope gate: VWAP must have moved WITH the trade by more than vws_min $ over this many 5-min bars (0 = off)
    vws_min: float = 0.0
    vws_cont: bool = False   # VWAP must also rise (fall) on EVERY bar of the vws_bars window, not just net over it
    adq_bars: int = 0        # ADDQ gate: net breadth must have moved WITH the trade by more than adq_min over this many bars (0 = off)
    adq_min: float = 0.0
    adq_level: bool = False  # ADDQ level gate: a call needs net breadth above zero at the signal bar, a put below
    hold: bool = False       # hold to the force close: no EMA9 trail/cut exit (the structural stop and the close remain)
    persist: int = 1         # bars in a row that must close beyond the range AND on the same side of VWAP before entry (1 = first close)
    be_r: float = 0.0        # move the stop to breakeven (entry underlying) at +be_r R (0 = off)


def load() -> tuple:
    import yfinance as yf
    d = yf.Ticker("QQQ").history(period="60d", interval="5m", prepost=False)
    d = d[(d.index.time >= dtime(9, 30)) & (d.index.time < dtime(16, 0))]
    d = d.rename(columns=str.title)[["Open", "High", "Low", "Close", "Volume"]]
    d["ema9"] = d["Close"].ewm(span=9, adjust=False).mean()
    d["sma20"] = d["Close"].rolling(20).mean()
    d["vavg"] = d["Volume"].rolling(20).mean().shift(1)
    tp = (d["High"] + d["Low"] + d["Close"]) / 3
    pv = (tp * d["Volume"]).groupby(d.index.date).cumsum()
    d["vwap"] = pv / d["Volume"].groupby(d.index.date).cumsum().replace(0, np.nan)
    days = sorted(set(d.index.date))
    vix = R.load_vix(days)
    return d, days, vix


BREADTH_T = BREADTH_V = None


def _addq(ts, _unused):
    """Latest net-breadth reading at the close of the 5-minute bar starting at ts (None when stale, > 3 min old)."""
    if ts is None or BREADTH_T is None:
        return None
    t = ts.timestamp() + 300
    k = int(np.searchsorted(BREADTH_T, t, side="right")) - 1
    return float(BREADTH_V[k]) if k >= 0 and t - BREADTH_T[k] <= 180 else None


def day_trade(g: pd.DataFrame, vix, cfg: Cfg, daily=None):
    if cfg.macro_skip:
        from trading_engine import macro_calendar as _M
        _d = g.index[0].date()
        if _M.is_event_day(_d) or _M.releases_on(_d):
            return None
    n_rng = cfg.rng // 5
    if len(g) < 60:
        return None
    rg = g.iloc[:n_rng]
    orh, orl = float(rg["High"].max()), float(rg["Low"].min())
    dayo = SimpleNamespace(vix=vix)
    rng_w = orh - orl
    cap_mid = False
    if cfg.cap_pct and rng_w > cfg.cap_pct / 100 * float(rg["Close"].iloc[-1]):
        if cfg.cap_mode == "skip":
            return None
        cap_mid = True
    fade = False
    if daily is not None:
        atr, gap = daily["atr14"], daily["gap"]
        if cfg.atr_mult and atr and rng_w >= cfg.atr_mult * atr:
            return None
        if cfg.gap_max and gap is not None and abs(gap) > cfg.gap_max:
            return None
        if cfg.regime:
            ok = {"prior_atr": daily["prior_lt_atr10"], "vix_sma": daily["vix_gt_sma10"]}
            ok["either"] = bool(ok["prior_atr"]) or bool(ok["vix_sma"])
            if not ok[cfg.regime]:
                return None
        if cfg.or_hi and atr:
            ratio = rng_w / atr
            if ratio > cfg.fade_above > 0:
                fade = True
            elif not (cfg.or_lo <= ratio <= cfg.or_hi):
                return None
    t = g.index.tz_localize(None) if g.index.tz is None else g.index.tz_convert("America/New_York").tz_localize(None)
    sig = None
    run_up = run_dn = 0
    for j in range(n_rng, len(g) - 1):
        if t[j].time() >= _t(cfg.entry_end):
            break
        c, vw = float(g["Close"].iloc[j]), float(g["vwap"].iloc[j])
        vok = cfg.vol <= 0 or (not np.isnan(g["vavg"].iloc[j]) and g["Volume"].iloc[j] >= cfg.vol * g["vavg"].iloc[j])
        if not vok:
            continue
        up_ok = c > orh and c > vw
        dn_ok = c < orl and c < vw
        if (cfg.vws_bars or cfg.adq_bars or cfg.adq_level) and (up_ok or dn_ok):
            sgn = 1 if up_ok else -1
            if cfg.vws_bars:
                if j - cfg.vws_bars < 0 or sgn * (float(g["vwap"].iloc[j]) - float(g["vwap"].iloc[j - cfg.vws_bars])) <= cfg.vws_min:
                    up_ok = dn_ok = False
                elif cfg.vws_cont and (sgn * np.diff(g["vwap"].iloc[j - cfg.vws_bars:j + 1].to_numpy(float)) < 0).any():
                    up_ok = dn_ok = False
            if (up_ok or dn_ok) and cfg.adq_level:
                level = _addq(g.index[j], 0)
                if level is None or sgn * level <= 0:
                    up_ok = dn_ok = False
            if (up_ok or dn_ok) and cfg.adq_bars:
                a_now, a_then = _addq(g.index[j], 0), _addq(g.index[j - cfg.adq_bars] if j - cfg.adq_bars >= 0 else None, 0)
                if a_now is None or a_then is None or sgn * (a_now - a_then) <= cfg.adq_min:
                    up_ok = dn_ok = False
        if up_ok:
            run_up, run_dn = run_up + 1, 0
        elif dn_ok:
            run_up, run_dn = 0, run_dn + 1
        else:
            run_up = run_dn = 0
        if run_up >= max(cfg.persist, 1):
            sig = (j, True)
            break
        if run_dn >= max(cfg.persist, 1):
            sig = (j, False)
            break
    if sig is None:
        return None
    j, up = sig
    call = (up != cfg.invert) != fade
    if cfg.rand_seed:
        import random
        call = random.Random(f"{cfg.rand_seed}-{g.index[0].date()}").random() < 0.5
    e = j + 1
    spot0 = float(g["Open"].iloc[e])
    k = R.strikes(spot0, call, R.Cfg(width=cfg.width))
    when0 = g.index[e].to_pydatetime().replace(tzinfo=None) + timedelta(seconds=10)
    def val(spot, when):
        return R.value(dayo, spot, when, k[0], k[1], call)
    ev = val(spot0, when0)
    if ev <= 0.05:
        return None
    fill = ev + HALF
    # the stop is on the UNDERLYING breakout side; "invert" trades the opposite option but keeps the same underlying stop logic
    if cfg.stop == "opp" and not cap_mid:
        lvl = orl if up else orh
    elif cfg.stop == "mid" or cap_mid:
        lvl = (orh + orl) / 2
    else:
        lvl = None
    risk = abs(spot0 - lvl) if lvl is not None else max(orh - orl, 0.25) / 2
    risk = max(risk, 0.10)
    wt = 1.0
    if cfg.size_risk:
        sl = lvl if lvl is not None else (spot0 - risk if up else spot0 + risk)
        risk_usd = max(ev - val(sl, when0 + timedelta(seconds=30)), 0.01) * 100
        if cfg.size_mode == "skip":
            wt = float(int(cfg.size_risk // risk_usd))
            if wt < 1:
                return None
        else:
            wt = cfg.size_risk / risk_usd
    legs = {"half15": [[0.5, None], [0.5, None]], "full1": [[1.0, None]], "trail": [[1.0, None]],
            "r15": [[1.0, None]], "r20": [[1.0, None]]}[cfg.scale]
    be_on = False
    best = 0.0
    def px(v):
        return max(v - HALF, 0.0)
    def finish(i_exit, v, why):
        for leg in legs:
            if leg[1] is None:
                leg[1] = px(v)
        pnl = wt * sum((leg[1] - fill - 2 * FEES) * 100 * leg[0] for leg in legs)
        return dict(day=g.index[0].date(), pnl=pnl, why=why, call=call)
    for i in range(e, len(g)):
        ts = t[i]
        o, h, l, c = (float(g[x].iloc[i]) for x in ("Open", "High", "Low", "Close"))
        when = g.index[i].to_pydatetime().replace(tzinfo=None)
        if ts.time() >= FORCE:
            return finish(i, val(o, when + timedelta(seconds=5)), "FORCE")
        fav = (h - spot0) if up else (spot0 - l)
        best = max(best, fav)
        # stop on the underlying (the breakout side's failure) or on the option
        cur = lvl
        if be_on and lvl is not None:
            cur = max(lvl, spot0) if up else min(lvl, spot0)
        if cfg.confirm_close:
            mid_ = (orh + orl) / 2
            if (c < mid_) if up else (c > mid_):
                return finish(i, val(c, when + timedelta(seconds=299)), "CLOSE_STOP")
        elif cur is not None:
            lvl_ = cur
            hit = (l <= lvl_) if up else (h >= lvl_)
            if hit:
                s = (min(o, lvl_) if up else max(o, lvl_))
                return finish(i, val(s, when + timedelta(seconds=30)), "BE" if be_on else "STOP")
        else:
            v_adv = val(l if up else h, when + timedelta(seconds=30))
            if (v_adv - ev) / ev * 100 <= -cfg.opt_pct:
                return finish(i, ev * (1 - cfg.opt_pct / 100), "STOP")
        # targets
        if cfg.scale == "half15" and legs[0][1] is None and fav >= 1.5 * risk:
            s = spot0 + 1.5 * risk if up else spot0 - 1.5 * risk
            legs[0][1] = px(val(s, when + timedelta(seconds=30)))
        elif cfg.scale in ("full1", "r15", "r20") and fav >= {"full1": 1.0, "r15": 1.5, "r20": 2.0}[cfg.scale] * risk:
            m = {"full1": 1.0, "r15": 1.5, "r20": 2.0}[cfg.scale]
            s = spot0 + m * risk if up else spot0 - m * risk
            return finish(i, val(s, when + timedelta(seconds=30)), "TARGET")
        if cfg.be_r and not be_on and fav >= cfg.be_r * risk:
            be_on = True
        if cfg.cut:
            ref = float(g[{"vwap": "vwap", "ema9": "ema9", "sma20": "sma20"}[cfg.cut]].iloc[i])
            if not np.isnan(ref) and ((c < ref) if up else (c > ref)):
                return finish(i, val(c, when + timedelta(seconds=299)), "CUT")
        if cfg.stag_min:
            held = (when + timedelta(minutes=5) - g.index[e].to_pydatetime().replace(tzinfo=None)).total_seconds() / 60
            if held >= cfg.stag_min and val(c, when + timedelta(seconds=299)) < ev:
                return finish(i, val(c, when + timedelta(seconds=299)), "STAG")
        # trail: a 5-minute close beyond the 9 EMA against us (after the half is out, or always for trail-only)
        trail_on = cfg.scale == "trail" or (cfg.scale == "half15" and legs[0][1] is not None)
        if cfg.hold:
            trail_on = False
        if trail_on and ((c < g["ema9"].iloc[i]) if up else (c > g["ema9"].iloc[i])):
            return finish(i, val(c, when + timedelta(seconds=299)), "EMA9")
        if cfg.tstop and (when - g.index[e].to_pydatetime().replace(tzinfo=None)).total_seconds() / 60 >= cfg.tstop and best < 0.5 * risk:
            return finish(i, val(c, when + timedelta(seconds=299)), "TIME")
    return finish(len(g) - 1, val(float(g["Close"].iloc[-1]), t[-1].to_pydatetime() + timedelta(seconds=299)), "EOD")


def _t(s: str):
    h, m = s.split(":")
    return dtime(int(h), int(m))


def daily_info(days) -> dict:
    import yfinance as yf
    dd = yf.Ticker("QQQ").history(period="1y", interval="1d")
    pc = dd["Close"].shift(1)
    tr = pd.concat([dd["High"] - dd["Low"], (dd["High"] - pc).abs(), (dd["Low"] - pc).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean().shift(1)           # known at the open
    atr10 = tr.rolling(10).mean().shift(1)
    prior_rng = (dd["High"] - dd["Low"]).shift(1)
    gap = (dd["Open"] / pc - 1) * 100
    vx = yf.Ticker("^VIX").history(period="1y", interval="1d")["Close"]
    vx.index = vx.index.date
    vsma = vx.rolling(10).mean()
    out = {}
    for ts in dd.index:
        dt = ts.date()
        prev = vx[vx.index < dt]
        vok = bool(len(prev) >= 10 and prev.iloc[-1] > prev.iloc[-10:].mean())   # prior close vs its 10-day SMA
        out[dt] = dict(atr14=None if np.isnan(atr.loc[ts]) else float(atr.loc[ts]),
                       gap=None if np.isnan(gap.loc[ts]) else float(gap.loc[ts]),
                       prior_lt_atr10=bool(not np.isnan(atr10.loc[ts]) and prior_rng.loc[ts] < atr10.loc[ts]),
                       vix_gt_sma10=vok)
    return out


DAILY: dict = {}


def run(d, days, vix, cfg: Cfg) -> list:
    out = []
    for dy in days:
        g = d[d.index.date == dy]
        r = day_trade(g, vix.get(dy), cfg, DAILY.get(dy))
        if r:
            out.append(r)
    return out


def stats(tr, days):
    n = len(days)
    h = n // 2
    cut = days[h]
    p = np.array([t["pnl"] for t in tr]) if tr else np.array([0.0])
    by = {}
    for t in tr:
        by[t["day"]] = by.get(t["day"], 0.0) + t["pnl"]
    a = sum(t["pnl"] for t in tr if t["day"] < cut) / h
    b = sum(t["pnl"] for t in tr if t["day"] >= cut) / (n - h)
    return dict(n=len(tr), per=float(p.mean()), day=float(p.sum() / n), win=float((p > 0).mean() * 100),
                worst=min(by.values()) if by else 0.0, h1=a, h2=b)


def fmt(s):
    return (f"n={s['n']:3d} $/trade {s['per']:+6.2f} $/day {s['day']:+6.2f} win {s['win']:3.0f}% "
            f"worst {s['worst']:+7.1f}  half1 {s['h1']:+6.2f} half2 {s['h2']:+6.2f}")


def main():
    d, days, vix = load()
    DAILY.update(daily_info(days))
    print(f"{len(days)} sessions {days[0]}..{days[-1]}; 5-minute bars with volume; fills cost; fixed tests, each also inverted\n")
    base = Cfg()
    sets = [
        ("baseline", base),
        ("A. size to $40 max risk, fractional contracts (hypothetical)", Cfg(size_risk=40.0, size_mode="scale")),
        ("A. size to $40 max risk, whole contracts only (skip when 1 lot risks more)", Cfg(size_risk=40.0, size_mode="skip")),
        ("A. same at $100", Cfg(size_risk=100.0, size_mode="skip")),
        ("B. prior-day range < 10-day ATR", Cfg(regime="prior_atr")),
        ("B. VIX above its 10-day SMA", Cfg(regime="vix_sma")),
        ("B. either", Cfg(regime="either")),
        ("C. breakout only when OR width 0.20-0.55 x ATR14", Cfg(or_lo=0.20, or_hi=0.55)),
        ("C. + fade (opposite side) when > 0.75 x ATR14, skip 0.55-0.75", Cfg(or_lo=0.20, or_hi=0.55, fade_above=0.75)),
    ]
    for label, c in sets:
        a = stats(run(d, days, vix, c), days)
        i = stats(run(d, days, vix, Cfg(**{**c.__dict__, "invert": True})), days)
        print(f"{label}\n   as pasted: {fmt(a)}\n   inverted : {fmt(i)}")
    import statistics
    ratios = []
    for dy in days:
        g = d[d.index.date == dy]
        if len(g) > 3 and DAILY.get(dy, {}).get("atr14"):
            ratios.append((g["High"].iloc[:3].max() - g["Low"].iloc[:3].min()) / DAILY[dy]["atr14"])
    print(f"\nOR width / ATR14 across the sessions: min {min(ratios):.2f} median {statistics.median(ratios):.2f} max {max(ratios):.2f}; "
          f"share in 0.20-0.55: {sum(0.20 <= x <= 0.55 for x in ratios) / len(ratios):.0%}, above 0.75: {sum(x > 0.75 for x in ratios) / len(ratios):.0%}")


def main_widths():
    global HALF
    d, days, vix = load()
    DAILY.update(daily_info(days))
    print(f"{len(days)} sessions {days[0]}..{days[-1]}; spread width, baseline ORB and filters B/C, each also inverted")
    for half in (0.01, 0.03):
        HALF = half
        print(f"--- half-spread cost per side ${half:.2f} (quotes measured ~$0.015) ---")
        for w in (1.0, 2.0, 3.0, 4.0, 5.0):
            for label, kw in (("baseline", {}), ("B prior<ATR10", {"regime": "prior_atr"}), ("C OR 0.2-0.55", {"or_lo": 0.20, "or_hi": 0.55})):
                c = Cfg(width=w, **kw)
                a = stats(run(d, days, vix, c), days)
                i = stats(run(d, days, vix, Cfg(**{**c.__dict__, "invert": True})), days)
                print(f"w{w:g} {label:14s} " + fmt(a) + f"   | inverse {i['day']:+6.2f}")
    HALF = 0.01


def main_tune():
    import random
    d, days, vix = load()
    DAILY.update(daily_info(days))
    n = len(days)
    train, test = days[:40], days[40:]
    print(f"{n} sessions; choose on the first {len(train)} ({train[0]}..{train[-1]}), judge on the last {len(test)} ({test[0]}..{test[-1]})")
    grid = [Cfg(width=w, stop=st, cut=cu, **fl, macro_skip=ms) for w in (2.0, 3.0, 4.0) for st in ("opp", "mid")
            for cu in ("", "vwap", "ema9", "sma20") for fl in ({}, {"regime": "prior_atr"}, {"or_lo": 0.20, "or_hi": 0.55})
            for ms in (False, True)]
    def split(c):
        tr = run(d, days, vix, c)
        a = [t for t in tr if t["day"] in set(train)]
        b = [t for t in tr if t["day"] in set(test)]
        return stats(a, train), stats(b, test)
    res = [(c, *split(c)) for c in grid]
    res.sort(key=lambda x: -x[1]["day"])
    print(f"{len(grid)} configs (width x stop x dynamic cut x filter x macro gate); ADDQ breadth is not available locally")
    print("top 6 by TRAIN $/day, with their TEST result:")
    for c, a, b in res[:6]:
        print(f"  w{c.width:g} {c.stop:3s} cut={c.cut or '-':5s} B/C={'B' if c.regime else ('C' if c.or_hi else '-')} macro={int(c.macro_skip)} "
              f"train {a['day']:+7.2f} (worst {a['worst']:+6.0f})  TEST {b['day']:+7.2f} (worst {b['worst']:+6.0f}, n={b['n']})")
    base = [(c, a, b) for c, a, b in res if c.width == 2.0 and c.stop == "opp" and not c.cut and not c.regime and not c.or_hi and not c.macro_skip][0]
    print(f"  baseline width 2: train {base[1]['day']:+.2f}  TEST {base[2]['day']:+.2f}")
    h1 = np.array([a["day"] for _, a, _ in res]); h2 = np.array([b["day"] for _, _, b in res])
    print(f"rank correlation train vs test over all configs: {np.corrcoef(h1, h2)[0, 1]:+.2f}; mean test {h2.mean():+.2f}/day")
    sel = res[0][2]["day"]
    nulls = []
    for sd in range(1, 9):
        rr = []
        for c in grid:
            cc = Cfg(**{**c.__dict__, "rand_seed": sd})
            rr.append((c, *split(cc)))
        rr.sort(key=lambda x: -x[1]["day"])
        nulls.append((rr[0][1]["day"], rr[0][2]["day"]))
    print("NULL (random option side, same signals, same search), best-on-train -> its TEST $/day:")
    print("  " + "  ".join(f"{a:+.1f}->{b:+.1f}" for a, b in nulls))
    print(f"  real search: best train {res[0][1]['day']:+.2f} -> TEST {sel:+.2f};  null mean best-train {np.mean([a for a, _ in nulls]):+.2f}, mean TEST {np.mean([b for _, b in nulls]):+.2f}")


def main_exits():
    d, days, vix = load()
    DAILY.update(daily_info(days))
    print(f"{len(days)} sessions {days[0]}..{days[-1]}; exit variants, each also inverted")
    sets = [("baseline (structural stop at the far side of the range, wick touch)", Cfg()),
            ("T1 stagnation exit at 20 min", Cfg(stag_min=20)),
            ("T2 stagnation exit at 25 min", Cfg(stag_min=25)),
            ("K  5-minute CLOSE beyond the range midpoint (no wick stop)", Cfg(confirm_close=True)),
            ("T1+K", Cfg(stag_min=20, confirm_close=True))]
    for label, c in sets:
        tr = run(d, days, vix, c)
        inv = run(d, days, vix, Cfg(**{**c.__dict__, "invert": True}))
        why = {}
        for t in tr:
            why.setdefault(t["why"], [0, 0.0])
            why[t["why"]][0] += 1
            why[t["why"]][1] += t["pnl"]
        print(label)
        print("   as pasted: " + fmt(stats(tr, days)))
        print("   inverted : " + fmt(stats(inv, days)))
        print("   exits    : " + "  ".join(f"{k} {v[0]} ({v[1]:+.0f})" for k, v in sorted(why.items())))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "exits":
        main_exits()
    elif len(sys.argv) > 1 and sys.argv[1] == "tune":
        main_tune()
    elif len(sys.argv) > 1 and sys.argv[1] == "widths":
        main_widths()
    else:
        main()
