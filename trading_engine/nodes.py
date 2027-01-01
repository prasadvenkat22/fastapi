"""The trading graph's two agents.

market_signals_agent reads the macro tape (breadth, VIX, yields, crude, and the
stored headline read) into a verdict and a halt flag. execution_risk_agent is
the deterministic rule engine: it manages the open position and, when flat,
enters on a 1-minute Bollinger band touch (section 260) -- the engine's only
entry since the old tier ladder and its windows were retired (section 261).
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import List
from zoneinfo import ZoneInfo

from GENAI.vector_stores import VoyageEmbeddings

from . import market_calendar, tradier_orders
from .breadth_history import RECENT_WINDOW_MINUTES, BreadthTrend, record_and_summarize
from .equity import (MAX_CONSECUTIVE_LOSSES, blocked_direction, consecutive_losses_today,
                     current_equity, entry_cap_reached, win_pause_active, midday_pause_active)
from . import playbook as PB
from . import exit_rules as XR
from . import orb_live, pullback9, squeeze_live
from . import pdhl_live
from .playbook import strikes_for, thresholds_for, window_for, window_for_direction
from .broker import (
    BEAR_PUT_SPREAD,
    BULL_CALL_SPREAD,
    MockBrokerClient,
    default_mock_broker,
    is_credit,
    option_type_for,
    estimate_spread_value,
    fill_price,
    round_to_strike,
)
NY = ZoneInfo("America/New_York")

from .data_feed import (MarketBreadth, TnxReading, VixReading, fetch_market_breadth, fetch_qqq_bars, fetch_oil, fetch_qqq_spot,
                        fetch_tnx, fetch_vix, chain_vertical, fetch_option_chain,
                        log_price_divergence, fetch_qqq_vwap_slope)
from .state import TradingState

logger = logging.getLogger(__name__)

KILL_SWITCH_PATH = "KILL_SWITCH.txt"

# Debit-spread strategy config — see execution_risk_agent below.
POSITION_BUDGET = float(os.getenv("TRADING_POSITION_BUDGET", "230"))
EMA9_CUT_ON = os.getenv("TRADING_ENGINE_EMA9_CUT", "false").lower() == "true"   # off by default; replay-only evidence
MIN_ONE_CONTRACT = os.getenv("TRADING_MIN_ONE_CONTRACT", "false").lower() == "true"   # section 249


def cap_to_buying_power(quantity: int, per_contract: float) -> int:
    """Contracts the account can actually pay for (section 239); 0 if unreadable.

    per_contract is what one contract ties up at the broker -- the debit on a
    debit spread, width minus credit on a credit one -- the same figure
    tradier_orders.opening_requirement checks, so an entry sized here is never
    refused there. Only while orders are live: paper runs and sweeps size as
    before.
    """
    if not tradier_orders.LIVE_ORDERS or quantity <= 0 or per_contract <= 0:
        return quantity
    bp = tradier_orders.buying_power()
    if bp is None:
        logger.warning("Buying power unreadable — no entry this cycle.")
        return 0
    fit = int(bp // per_contract)
    if fit < quantity:
        logger.info(
            "Buying power: $%.2f pays for %d contract(s) at $%.0f each — sizing %d, not %d.",
            bp, fit, per_contract, fit, quantity)
        return fit
    return quantity

# Share of the budget the opening trade may consume. The remainder is held
# back to fund scale-ins.
#
# This has to be below 1.0 for scale-ins to exist at all. estimate_spread_
# quantity() buys as many contracts as the amount handed to it affords, so
# passing the whole budget left available_cash at exactly $0 on every entry
# — and the buy-more gate, which requires cash on hand, could therefore
# never pass at any budget. Rule 3 of the exit ladder was unreachable.
# 0.10, calibrated for the credit structure this playbook now trades.
#
# A credit vertical is sized on capital at RISK (width - credit, ~$260 a
# contract) rather than the premium collected, so 0.10 of a $10k book buys 3
# spreads and puts ~$780 -- 7.8% -- at risk in one position. Measured over 60
# sessions that is +57.04 a day against a 639 maximum drawdown, versus +14.13
# and 165 at 0.04. Doubling again to 0.20 roughly doubles the return and puts
# 18% of the account into a single 0DTE position, which is the wrong side of
# the trade for a structure whose losses are rare and large.
#
# Note if TRADING_ENABLED_WINDOWS is set back to ALL: at ~$183 a debit
# contract this same fraction buys 5, and one -30% stop is $274 against a
# $200 daily cap, so the cap halts the day on a single loss. Lower the
# fraction alongside re-enabling the debit windows.
ENTRY_FRACTION = float(os.getenv("TRADING_ENTRY_FRACTION", "0.10"))

# Share of the day's risk budget a window gets when it names none of its own,
# and the share a post-loss re-entry gets whatever window it is in.
#
# Re-entries are budgeted separately because they are a different trade: the
# tape has just disagreed with the setup. equity.REENTRY_COOLDOWN_MINUTES
# measured every extra shot after a loss as costing money on average (+51.17
# a day at no cooldown, +58.13 at thirty minutes, monotonic), so the shot
# that survives the cooldown gets the smaller allowance, not the larger one.
DEFAULT_RISK_SHARE = float(os.getenv("TRADING_DEFAULT_RISK_SHARE", "0.20"))
REENTRY_RISK_SHARE = float(os.getenv("TRADING_REENTRY_RISK_SHARE", "0.30"))

# Opening warmup. Entries wait this many minutes after the bell so the
# opening auction's whipsaws don't get read as a trend; position management
# is unaffected and runs from the first cycle.
MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE = 9, 30
WARMUP_MINUTES = int(os.getenv("TRADING_WARMUP_MINUTES", "15"))

# Hard flatten time. 15:45 leaves half an hour of contract life (expiry is
# 16:15, see broker.EXPIRY_HOUR). TRADING_FORCE_CLOSE_TIME wins when set; else
# the settings page's single force-close row, TRADING_ORPHAN_FORCE_CLOSE, so
# the engine and the exit ladder flatten at the same minute (section 261).
_force_close_raw = (os.getenv("TRADING_FORCE_CLOSE_TIME")
                    or os.getenv("TRADING_ORPHAN_FORCE_CLOSE") or "15:45")
try:
    FORCE_CLOSE_HOUR, FORCE_CLOSE_MINUTE = (int(p) for p in _force_close_raw.split(":"))
except ValueError:
    FORCE_CLOSE_HOUR, FORCE_CLOSE_MINUTE = 15, 45


BAND_TOUCH_PERIOD = int(float(os.getenv("TRADING_BAND_TOUCH_PERIOD", "20") or 20))
BAND_TOUCH_SD = float(os.getenv("TRADING_BAND_TOUCH_SD", "2.5") or 2.5)
# VOLATILITY-ADAPTIVE BAND (section 275). 2026-11-02 the 2-SD band fired mid-move
# on a fast day: a put at the top of a +$2.8 spike, a call into a $3 drop, both
# stopped. Replay (28 sessions, scripts/replay_band_touch.py bands): a FIXED
# 2.5/3.0 SD kills the edge (+20 -> +1/day), but widening only when the last
# VOL_BARS closes span more than VOL_PCT percent of price held expectancy
# (+22/day at 0.35%) and cut the worst day -94 -> -52 (half 2 weaker, +14.7 vs
# +20.4). Protection, not a profit fix. SD_HI 0 or VOL_PCT 0 = off (old band).
BAND_TOUCH_SD_HI = float(os.getenv("TRADING_BAND_TOUCH_SD_HI", "3") or 0)
BAND_TOUCH_VOL_PCT = float(os.getenv("TRADING_BAND_TOUCH_VOL_PCT", "0.35") or 0)
BAND_TOUCH_VOL_BARS = int(float(os.getenv("TRADING_BAND_TOUCH_VOL_BARS", "30") or 30))
# SMA SLOPE TURN entries (off by default): price reaches the SLOPE_SD band, then the
# SLOPE_PERIOD-SMA turns back within SLOPE_WAIT minutes with the 9-EMA already pointing
# the same way, and ADDQ has moved that way over ADDQ_SLOPE_MINUTES. Call after a
# lower-band touch, put after an upper-band one; none of the other directional gates
# apply. Trades follow the win-to-continue chain, at SLOPE_CONTRACTS each.
# Replay of 60 sessions on real option prices (to 2026-12-29, without the chain):
# +$971 at zero slippage, +$561 at 1c, +$161 at 2c. Picked from 4,800 settings, so
# treat it as unproven.
BAND_TOUCH_SLOPE_MODE = os.getenv("TRADING_BAND_TOUCH_SLOPE_MODE", "false").lower() == "true"
BAND_TOUCH_SLOPE_PERIOD = int(float(os.getenv("TRADING_BAND_TOUCH_SLOPE_PERIOD", "10") or 10))
BAND_TOUCH_SLOPE_SD = float(os.getenv("TRADING_BAND_TOUCH_SLOPE_SD", "2") or 2)
BAND_TOUCH_SLOPE_WAIT = int(float(os.getenv("TRADING_BAND_TOUCH_SLOPE_WAIT", "5") or 5))
BAND_TOUCH_SLOPE_MAX_TRADES = int(float(os.getenv("TRADING_BAND_TOUCH_SLOPE_MAX_TRADES", "4") or 0))
BAND_TOUCH_SLOPE_CONTRACTS = max(1, int(float(os.getenv("TRADING_BAND_TOUCH_SLOPE_CONTRACTS", "1") or 1)))
BAND_TOUCH_PLAYBOOK = "BAND_TOUCH:TOUCH"
SLOPE_LAST_ENTRY_MINUTES = 30       # no new slope entry this close to the session's end
# A band touch still open after this many minutes is closed (0 = off). Exit replay, same 60
# sessions with fees and the trade chain: 40 min lifted the total from +$59 to +$240 at 2c
# and +$379 to +$532 at 1c, and made the average loss smaller.
BAND_TOUCH_MAX_HOLD_MINUTES = int(float(os.getenv("TRADING_BAND_TOUCH_MAX_HOLD_MINUTES", "40") or 0))


def band_time_up(position, now: datetime) -> bool:
    """True once a band touch position has been open BAND_TOUCH_MAX_HOLD_MINUTES."""
    opened = getattr(position, "opened_at", None)
    if not BAND_TOUCH_SLOPE_MODE or BAND_TOUCH_MAX_HOLD_MINUTES <= 0 or opened is None:
        return False
    if not (getattr(position, "playbook", "") or "").startswith("BAND_TOUCH"):
        return False
    try:
        if isinstance(opened, str):
            opened = datetime.fromisoformat(opened)
    except ValueError:
        return False
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    return (now - opened).total_seconds() >= BAND_TOUCH_MAX_HOLD_MINUTES * 60


def slope_turn(bars) -> "str | None":
    """'LOWER' (call), 'UPPER' (put) or None, from closed 1-minute bars: the SMA turned on
    the newest bar with the 9-EMA moving the same way, and a bar within the last SLOPE_WAIT
    minutes reached that side's band (measured on the closes before it). Touches before
    09:39 ET do not count."""
    p = BAND_TOUCH_SLOPE_PERIOD
    close = bars["Close"].astype(float)
    if len(close) < p + 2:
        return None
    sma = close.rolling(p).mean()
    d, prev = sma.iloc[-1] - sma.iloc[-2], sma.iloc[-2] - sma.iloc[-3]
    side = "LOWER" if d > 0 >= prev else ("UPPER" if d < 0 <= prev else None)
    if side is None:
        return None
    ema = close.ewm(span=9, adjust=False).mean()
    ema_d = ema.iloc[-1] - ema.iloc[-2]
    if not (ema_d > 0 if side == "LOWER" else ema_d < 0):
        return None
    mid, sd = sma.shift(1), close.rolling(p).std().shift(1)
    low = bars["Low"].astype(float) <= mid - BAND_TOUCH_SLOPE_SD * sd
    high = (bars["High"].astype(float) >= mid + BAND_TOUCH_SLOPE_SD * sd) & ~low
    hit = low if side == "LOWER" else high
    at = bars.index.tz_convert(NY)
    recent = (at >= at[-1] - timedelta(minutes=BAND_TOUCH_SLOPE_WAIT)) & (at.time >= datetime(2000, 1, 1, 9, 39).time())
    return side if bool((hit.to_numpy() & recent).any()) else None


def slope_refusal(bullish: bool, state: dict, now: datetime) -> "str | None":
    """Why a slope signal is not taken: too late, ADDQ not moving with it, or the day's trades used."""
    if slope_entry_closed(now):
        return "too close to the session's end for a new entry"
    r, ago = addq_ratio(state), state.get("breadth_ratio_ago")
    if r is None or ago is None:
        return "ADDQ direction unknown -- no entry"
    if not (r - float(ago)) * (1 if bullish else -1) > 0:
        return f"ADDQ moved {r - float(ago):+.2f}, not {'up' if bullish else 'down'} -- no {'call' if bullish else 'put'}"
    day = f"{now:%Y-%m-%d}"
    cap = BAND_TOUCH_SLOPE_MAX_TRADES or 10 ** 6
    if os.getenv("TRADING_WIN_TO_CONTINUE", "true").lower() == "true":      # unset: keep the win rule
        cap = pullback9.chain_cap(pullback9._closes(day, BAND_TOUCH_PLAYBOOK), BAND_TOUCH_SLOPE_MAX_TRADES,
                                  free=pullback9.free_trades("TRADING_BAND_TOUCH_FREE_TRADES", 2))
    taken = pullback9.trades_taken(day, BAND_TOUCH_PLAYBOOK)
    if taken >= cap:
        return f"{taken} trades today and the next is not unlocked (cap {cap})"
    return None


def slope_entry_closed(now: datetime) -> bool:
    end = market_calendar.close_time_for(now.date())
    return now.hour * 60 + now.minute >= end.hour * 60 + end.minute - SLOPE_LAST_ENTRY_MINUTES


def effective_band_sd(close) -> float:
    """BAND_TOUCH_SD, or BAND_TOUCH_SD_HI when the last VOL_BARS closes (before the
    live price) span more than VOL_PCT percent of their mean. Needs VOL_BARS closes;
    with fewer it stays on the normal width."""
    if BAND_TOUCH_SD_HI <= 0 or BAND_TOUCH_VOL_PCT <= 0 or len(close) < BAND_TOUCH_VOL_BARS:
        return BAND_TOUCH_SD
    w = close.iloc[-BAND_TOUCH_VOL_BARS:]
    span = (float(w.max()) - float(w.min())) / float(w.mean()) * 100
    return max(BAND_TOUCH_SD, BAND_TOUCH_SD_HI) if span > BAND_TOUCH_VOL_PCT else BAND_TOUCH_SD
# TREND CHECK (section 268). On 10-05 QQQ trended up all day (751 -> 755):
# upper-band puts lost -26 and -24 as price rode the band, lower-band calls
# won. On: no put while the 1-minute 20-SMA has risen more than
# TREND_MIN dollars over the last TREND_BARS minutes, no call while it has
# fallen that much. Off by default.
BAND_TOUCH_TREND_CHECK = os.getenv("TRADING_BAND_TOUCH_TREND_CHECK", "false").lower() == "true"
BAND_TOUCH_TREND_BARS = int(float(os.getenv("TRADING_BAND_TOUCH_TREND_BARS", "30") or 30))
BAND_TOUCH_TREND_MIN = float(os.getenv("TRADING_BAND_TOUCH_TREND_MIN", "0.25") or 0.25)
# MACRO GATE and MACD CHECK (section 269, operator's checklist). Calls need the
# 10Y not up more than MACRO_YIELD_BPS vs the open, crude not up more than
# MACRO_OIL_PCT, and the QQQ macro news not bearish; puts the mirror (not
# falling that much, news not bullish). MACD: the 1-minute histogram (12/26/9)
# rising for a call (the drop is losing speed), falling for a put. Both off.
# EMA9 SLOPE ENTRIES: replay (36 sessions) 8-bar slope, flat zone 0: +19.1/day vs +18.7
# for the band fade, worst day -107 vs -108. A tie, so it ships off.
BAND_TOUCH_EMA_MODE = os.getenv("TRADING_BAND_TOUCH_EMA_MODE", "true").lower() == "true"
BAND_TOUCH_EMA_BARS = int(float(os.getenv("TRADING_BAND_TOUCH_EMA_BARS", "5") or 5))
BAND_TOUCH_EMA_MIN = float(os.getenv("TRADING_BAND_TOUCH_EMA_MIN", "0") or 0)
# EMA9/SMA20 REGIME: 0 = off (the EMA9 turn alone), 1 = the turn AND the regime (EMA9 beyond the
# 20-SMA on the trade side, both rising/falling, gap >= EMA_GAP and widening), 2 = the regime alone
# (can fire every minute; cooldowns and the entry cap pace it).
BAND_TOUCH_EMA_REGIME = int(float(os.getenv("TRADING_BAND_TOUCH_EMA_REGIME", "2") or 0))
# VWAP SLOPE CONFIRMATION (EMA modes only): a call needs the session VWAP up more than
# VWAP_SLOPE_MIN dollars over the last VWAP_SLOPE_BARS closed minutes, a put down by that much.
# 0 bars = off. Replay (21 sessions with volume), regime 2 + SMA trend check: worst day -185 ->
# -78 at 20 bars / $0.05 while $/day stayed ~+33; neighbouring settings gave +17..+33, so the
# protection is the dependable part, the profit is not.
BAND_TOUCH_VWAP_SLOPE_BARS = int(float(os.getenv("TRADING_BAND_TOUCH_VWAP_SLOPE_BARS", "0") or 0))
# The VWAP slope gate on CALLS applies only up to this time (ET, HH:MM); puts keep it all day. Later in the day the cumulative
# session VWAP barely moves over an hour, so the gate refuses nearly everything. 16:00 = all day.
BAND_TOUCH_VWAP_UNTIL = os.getenv("TRADING_BAND_TOUCH_VWAP_UNTIL", "12:00") or "12:00"
BAND_TOUCH_VWAP_SLOPE_MIN = float(os.getenv("TRADING_BAND_TOUCH_VWAP_SLOPE_MIN", "0.03") or 0)
BAND_TOUCH_EMA_GAP = float(os.getenv("TRADING_BAND_TOUCH_EMA_GAP", "0") or 0)
# Minutes over which the regime tests that the 20-SMA is rising/falling; 0 = the EMA window.
# Replay (45 sessions, applied exits): 5 bars +27.7/day, 3 bars +27.4, 2 bars +24.8, 1 bar +23.5,
# no SMA test +15.5 -- the test filters whipsaws, so shorten it only to 3.
BAND_TOUCH_SMA_SLOPE_BARS = int(float(os.getenv("TRADING_BAND_TOUCH_SMA_SLOPE_BARS", "3") or 0))
# CALLS ON THE BAND FADE (EMA modes only). The EMA9/SMA20 regime takes the PUTS; CALLS come from
# the classic lower-band touch with the 20-SMA trend check, so a bounce can still be bought but a
# call is never taken just because the regime is long. Replay (43 sessions, mid +/- 0.01 + fees):
# regime puts +16.5/day, regime calls -24/day (3% of call configs positive), band-fade calls
# -4.6/day; regime puts + fade calls +11.9/day, worst day -125. The sample is a falling market, so
# the call side is insurance for a bounce, not a measured edge.
BAND_TOUCH_CALLS_ON_FADE = os.getenv("TRADING_BAND_TOUCH_CALLS_ON_FADE", "false").lower() == "true"
BAND_TOUCH_MACRO_GATE = os.getenv("TRADING_BAND_TOUCH_MACRO_GATE", "false").lower() == "true"
# ADDQ level gate (0 = off). Net advancers over the basket, as a share of it (-1..+1): no put while
# it is above +LEVEL, no call while it is below -LEVEL. Replay, 19 sessions: +0.3 held up in both halves.
BAND_TOUCH_ADDQ_LEVEL = float(os.getenv("TRADING_BAND_TOUCH_ADDQ_LEVEL", "0"))
# ADDQ direction gate: a call needs ADDQ UP and a put needs ADDQ DOWN by more than this much
# (net ratio) over TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES (read in breadth_history). 0 minutes = off.
# Pre-market bars (from 04:00) feed the 1-minute band and the EMA9/SMA20 regime, so signals exist
# from the open instead of ~09:57. Same bars, a continuous series; the volume is thin.
BAND_TOUCH_PREMARKET = os.getenv("TRADING_BAND_TOUCH_PREMARKET", "true").lower() == "true"
BAND_TOUCH_ADDQ_ENTRY_MIN = float(os.getenv("TRADING_BAND_TOUCH_ADDQ_ENTRY_MIN", "0.2") or 0)
BAND_TOUCH_ADDQ_SLOPE_MIN = float(os.getenv("TRADING_BAND_TOUCH_ADDQ_SLOPE_MIN", "0.01") or 0)
BAND_TOUCH_ADDQ_SLOPE_MINUTES = float(os.getenv("TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES", "0") or 0)
BAND_TOUCH_MACRO_YIELD_BPS = float(os.getenv("TRADING_BAND_TOUCH_MACRO_YIELD_BPS", "2") or 2)
BAND_TOUCH_MACRO_OIL_PCT = float(os.getenv("TRADING_BAND_TOUCH_MACRO_OIL_PCT", "0.5") or 0.5)
BAND_TOUCH_MACD_CHECK = os.getenv("TRADING_BAND_TOUCH_MACD_CHECK", "false").lower() == "true"
_NEWS_BEARISH = {"BEARISH", "VERY_BEARISH"}
_NEWS_BULLISH = {"BULLISH", "VERY_BULLISH"}
_news_cache: dict = {}
# The 20-SMA exit only books once the spread is up at least this much (section
# 266). 10-05 12:22 ET: QQQ reached the 20-SMA in a $0.48-wide band and the
# exit sold a 751/753 call spread at +0.3%, $0. Below the floor the position
# keeps its take profit, stop and force close. 0 = the old behaviour.
BAND_TOUCH_MIN_PROFIT_PCT = float(os.getenv("TRADING_BAND_TOUCH_MIN_PROFIT_PCT", "20") or 0)


# No NEW put spreads after this time (ET, HH:MM): late-day gamma makes a short-dated QQQ put
# spread swing too hard. Calls are unaffected. 16:00 = no cutoff.
BAND_TOUCH_PUT_END = os.getenv("TRADING_BAND_TOUCH_PUT_END", "14:00") or "14:00"


# Chasing filter (0 = off): no call within this % of the day's HIGH and no put within this % of
# the day's LOW (position in the regular-session range). Skipped while the range is under
# EXTREME_MIN_RANGE dollars, when every price is "at an extreme".
BAND_TOUCH_EXTREME_PCT = float(os.getenv("TRADING_BAND_TOUCH_EXTREME_PCT", "0") or 0)
BAND_TOUCH_PUT_TREND_MINUTES = int(float(os.getenv("TRADING_BAND_TOUCH_PUT_TREND_MINUTES", "30") or 0))
BAND_TOUCH_PUT_BELOW_SMA = os.getenv("TRADING_BAND_TOUCH_PUT_BELOW_SMA", "true").lower() == "true"
BAND_TOUCH_PUT_BELOW_OPEN = os.getenv("TRADING_BAND_TOUCH_PUT_BELOW_OPEN", "false").lower() == "true"
BAND_TOUCH_CALL_ABOVE_OPEN = os.getenv("TRADING_BAND_TOUCH_CALL_ABOVE_OPEN", "false").lower() == "true"
BAND_TOUCH_CALL_TREND_MINUTES = int(float(os.getenv("TRADING_BAND_TOUCH_CALL_TREND_MINUTES", "30") or 0))
BAND_TOUCH_EXTREME_ADDQ_EXEMPT = float(os.getenv("TRADING_BAND_TOUCH_EXTREME_ADDQ_EXEMPT", "0.15") or 0)
BAND_TOUCH_EXTREME_MIN_RANGE = float(os.getenv("TRADING_BAND_TOUCH_EXTREME_MIN_RANGE", "1.5") or 0)


def extreme_refusal(bullish: bool, tb: dict, state: "dict | None" = None) -> "str | None":
    pos, rng = tb.get("range_pos"), tb.get("day_range")
    if BAND_TOUCH_EXTREME_PCT <= 0 or pos is None or rng is None or rng < BAND_TOUCH_EXTREME_MIN_RANGE:
        return None
    ex = BAND_TOUCH_EXTREME_ADDQ_EXEMPT
    if ex > 0 and state:
        r = state.get("breadth_net_ratio")
        # Strong breadth in the trade's direction: a strong trend keeps making new highs/lows.
        if r is not None and ((bullish and float(r) >= ex) or (not bullish and float(r) <= -ex)):
            return None
    if bullish and pos >= 100.0 - BAND_TOUCH_EXTREME_PCT:
        return f"call refused: QQQ is at {pos:.0f}% of the day's range (top {BAND_TOUCH_EXTREME_PCT:g}%), chasing the high"
    if not bullish and pos <= BAND_TOUCH_EXTREME_PCT:
        return f"put refused: QQQ is at {pos:.0f}% of the day's range (bottom {BAND_TOUCH_EXTREME_PCT:g}%), chasing the low"
    return None


def put_trend_refusal(bullish: bool, tb: dict) -> "str | None":
    """A put needs QQQ's own trend down: below its price N minutes ago and/or below its 20-SMA."""
    if bullish:
        return None
    spot, ago, mid = tb.get("spot"), tb.get("px_ago"), tb.get("mid")
    if BAND_TOUCH_PUT_TREND_MINUTES > 0:
        if spot is None or ago is None:
            return f"put refused: no QQQ price from {BAND_TOUCH_PUT_TREND_MINUTES} min ago"
        if spot >= ago:
            return (f"put refused: QQQ {spot:.2f} is not below its {ago:.2f} of "
                    f"{BAND_TOUCH_PUT_TREND_MINUTES} min ago (no downtrend)")
    op = tb.get("day_open")
    if BAND_TOUCH_PUT_BELOW_OPEN and spot is not None and op is not None and spot >= op:
        return f"put refused: QQQ {spot:.2f} is above the session open {op:.2f} (rising day)"
    if BAND_TOUCH_PUT_BELOW_SMA and spot is not None and mid is not None and spot >= mid:
        return f"put refused: QQQ {spot:.2f} is not below its 20-SMA {mid:.2f}"
    return None


def call_open_refusal(bullish: bool, tb: dict) -> "str | None":
    """Mirror of the put rule: no call while QQQ is below the session open (a falling day)."""
    if not bullish or not BAND_TOUCH_CALL_ABOVE_OPEN:
        return None
    spot, op = tb.get("spot"), tb.get("day_open")
    if spot is not None and op is not None and spot <= op:
        return f"call refused: QQQ {spot:.2f} is below the session open {op:.2f} (falling day)"
    return None


def call_trend_ok(bullish: bool, tb: dict) -> bool:
    """A call may skip the ADDQ gate (never the chasing filter) when QQQ's own trend is up: above its price
    N minutes ago AND above its 20-SMA (breadth can lag an index that keeps rising)."""
    if not bullish:
        # Mirror: a put that already passed put_trend_refusal (below its price N min ago and,
        # if set, below the 20-SMA) is allowed on QQQ's own downtrend, skipping ADDQ only.
        return BAND_TOUCH_PUT_TREND_MINUTES > 0 and BAND_TOUCH_PUT_BELOW_SMA
    if BAND_TOUCH_CALL_TREND_MINUTES <= 0:
        return False
    spot, ago, mid = tb.get("spot"), tb.get("px_up_ago"), tb.get("mid")
    return None not in (spot, ago, mid) and spot > ago and spot > mid


def put_cutoff_refusal(bullish: bool) -> "str | None":
    if bullish:
        return None
    try:
        h, m = BAND_TOUCH_PUT_END.split(":")
        now = datetime.now(NY)
        if now.time() > now.replace(hour=int(h), minute=int(m)).time():
            return f"no new put spreads after {BAND_TOUCH_PUT_END} ET (late-day gamma)"
    except Exception:
        return None
    return None


def _vwap_gate_active() -> bool:
    """True while the clock (ET) is at or before TRADING_BAND_TOUCH_VWAP_UNTIL."""
    try:
        h, m = BAND_TOUCH_VWAP_UNTIL.split(":")
        return datetime.now(NY).time() <= datetime.now(NY).replace(hour=int(h), minute=int(m)).time()
    except Exception:
        return True


def _band_touch() -> "dict | None":
    """The 1-minute band and the live price, for TRADING_BAND_TOUCH.

    Band: BAND_TOUCH_PERIOD closed 1-minute bars, mean +/- BAND_TOUCH_SD sample
    standard deviations (the same construction as the 5-minute band). Price:
    a live Tradier quote, falling back to the newest 1-minute bar. Returns
    {spot, mid, upper, lower, touch} with touch 'LOWER', 'UPPER' or None, or
    None when the data is missing -- which means no entry and no band exit.
    """
    try:
        bars = fetch_qqq_bars(period="1d", interval="1m", prepost=BAND_TOUCH_PREMARKET)
        close = bars["Close"].astype(float)
        period = BAND_TOUCH_SLOPE_PERIOD if BAND_TOUCH_SLOPE_MODE else BAND_TOUCH_PERIOD
        if len(close) < period:
            return None
        last = close.iloc[-period:]
        mid, sd = float(last.mean()), float(last.std())
        spot = None
        try:
            from .data_feed import _tradier_quote
            q = _tradier_quote("QQQ") or {}
            spot = float(q.get("last") or 0) or None
        except Exception:
            spot = None
        spot = spot or float(fetch_qqq_spot())
        try:
            reg = bars[bars.index.tz_convert(NY).time >= datetime(2000, 1, 1, 9, 30).time()]
            day_hi, day_lo = max(float(reg["High"].max()), spot), min(float(reg["Low"].min()), spot)
            day_range = day_hi - day_lo
            try:
                day_open = float(reg["Open"].iloc[0]) if len(reg) else None
            except Exception:
                day_open = None
            range_pos = (spot - day_lo) / day_range * 100.0 if day_range > 0 else None
        except Exception:
            day_range = range_pos = None
            day_open = None
        k = effective_band_sd(close)
        upper, lower = mid + k * sd, mid - k * sd
        touch = "LOWER" if spot <= lower else ("UPPER" if spot >= upper else None)
        slope = None
        n = BAND_TOUCH_PERIOD + BAND_TOUCH_TREND_BARS
        if BAND_TOUCH_TREND_BARS > 0 and len(close) >= n:
            then = float(close.iloc[-n:-BAND_TOUCH_TREND_BARS].mean())
            slope = mid - then                    # $ change of the 20-SMA
        hist = hist_prev = None
        if len(close) >= 35:
            macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
            h = macd - macd.ewm(span=9, adjust=False).mean()
            hist, hist_prev = float(h.iloc[-1]), float(h.iloc[-2])
        ema_signal = None
        nb = BAND_TOUCH_EMA_BARS
        if BAND_TOUCH_EMA_MODE and not BAND_TOUCH_SLOPE_MODE and len(close) >= nb + 3:
            e = close.ewm(span=9, adjust=False).mean()
            s_now, s_prev = float(e.iloc[-1] - e.iloc[-1 - nb]), float(e.iloc[-2] - e.iloc[-2 - nb])
            m = BAND_TOUCH_EMA_MIN
            if s_prev < -m and s_now >= -m:
                ema_signal = "CALL"      # was falling, now flat or rising
            elif s_prev > m and s_now <= m:
                ema_signal = "PUT"       # was rising, now stalled or falling
            if BAND_TOUCH_EMA_REGIME and len(close) >= BAND_TOUCH_PERIOD + nb + 2:
                # EMA9 vs SMA20 regime: both sloping the same way, gap past EMA_GAP and widening.
                p = BAND_TOUCH_PERIOD
                sb = BAND_TOUCH_SMA_SLOPE_BARS or nb
                sma_then = float(close.iloc[-p - sb:-sb].mean())
                sma_prev = float(close.iloc[-p - 1:-1].mean())
                gap, gap_prev = float(e.iloc[-1]) - mid, float(e.iloc[-2]) - sma_prev
                up = gap >= BAND_TOUCH_EMA_GAP and gap > gap_prev and s_now > m and mid - sma_then > 0
                dn = -gap >= BAND_TOUCH_EMA_GAP and gap < gap_prev and s_now < -m and mid - sma_then < 0
                if BAND_TOUCH_EMA_REGIME == 1:     # regime AND the EMA9 turn
                    up, dn = up and ema_signal == "CALL", dn and ema_signal == "PUT"
                ema_signal = "CALL" if up else ("PUT" if dn else None)
            elif BAND_TOUCH_EMA_REGIME:
                # Too few bars for the regime (needs PERIOD + EMA_BARS + 2, ~09:57): the plain EMA
                # turn is counter-trend and was never what the regime replay tested, so no signal.
                ema_signal = None
            if ema_signal and BAND_TOUCH_VWAP_SLOPE_BARS > 0                     and (ema_signal == "PUT" or _vwap_gate_active()):   # puts: VWAP all day
                vwap_slope = fetch_qqq_vwap_slope(BAND_TOUCH_VWAP_SLOPE_BARS)
                if vwap_slope is None:
                    logger.info("EMA9 %s signal refused: VWAP slope unavailable.", ema_signal)
                    ema_signal = None
                elif ((ema_signal == "CALL" and vwap_slope <= BAND_TOUCH_VWAP_SLOPE_MIN)
                      or (ema_signal == "PUT" and vwap_slope >= -BAND_TOUCH_VWAP_SLOPE_MIN)):
                    logger.info("EMA9 %s signal refused: VWAP moved %+.3f over %d min "
                                "(needs %s $%.2f).", ema_signal, vwap_slope,
                                BAND_TOUCH_VWAP_SLOPE_BARS,
                                "above" if ema_signal == "CALL" else "below -", BAND_TOUCH_VWAP_SLOPE_MIN)
                    ema_signal = None
            if ema_signal:
                logger.info("EMA9 slope %+.3f (prev %+.3f over %d min) -> %s signal.",
                            s_now, s_prev, nb, ema_signal)
        px_ago = None
        if BAND_TOUCH_PUT_TREND_MINUTES > 0 and len(close) > BAND_TOUCH_PUT_TREND_MINUTES:
            px_ago = float(close.iloc[-1 - BAND_TOUCH_PUT_TREND_MINUTES])
        px_up_ago = None
        if BAND_TOUCH_CALL_TREND_MINUTES > 0 and len(close) > BAND_TOUCH_CALL_TREND_MINUTES:
            px_up_ago = float(close.iloc[-1 - BAND_TOUCH_CALL_TREND_MINUTES])
        slope_signal = slope_turn(bars) if BAND_TOUCH_SLOPE_MODE else None
        return {"slope_signal": slope_signal, "day_open": day_open, "px_up_ago": px_up_ago, "spot": spot, "mid": mid, "upper": upper, "lower": lower, "touch": touch, "px_ago": px_ago,
                "ema9": float(close.ewm(span=9, adjust=False).mean().iloc[-1]) if len(close) >= 10 else None,
                "last_close": float(close.iloc[-1]),
                "ema_signal": ema_signal, "range_pos": range_pos, "day_range": day_range, "slope": slope, "macd_hist": hist, "macd_hist_prev": hist_prev}
    except Exception:
        logger.exception("Band touch: could not read the 1-minute band.")
        return None


# Most of equity ONE position may put at structural risk -- not at stop risk.
#
# Every other control in this engine governs the loss the rules intend: the
# stop, the risk share, the daily cap. None of them governs the loss the
# market can impose. A credit spread's stop is a percentage of the credit
# collected, perhaps $59 a contract; its structural maximum is width minus
# credit, $341 a contract, and a gap through both strikes pays the second
# number, not the first. The daily cap does not help -- it halts new entries
# after realised losses and cannot close the distance on a position already
# open.
#
# That gap is invisible while size is small and is the whole story once size
# is the thing being raised. Swept over 60 sessions, daily P&L scales almost
# perfectly linearly with the entry fraction (+71.53/day at 10%, +225.44 at
# 30%) precisely because those sessions contained no gap -- the short strike
# held in 89% of them and the stop caught the rest. Sizing off that curve is
# sizing off a sample that never met the risk being taken.
#
# 0.15: one position may put 15% of the account at structural risk. At
# today's equity that is four credit contracts, and it is the constraint that
# binds rather than the capital fraction.
MAX_POSITION_RISK_PCT = float(os.getenv("TRADING_MAX_POSITION_RISK_PCT", "0.15"))

# A debit spread cannot be worth more than its width, so the most a position
# can ever gain is (width - entry debit) / entry debit — and the entry debit
# rises through the day as time value drains, which lowers that ceiling as
# the session runs on. Measured on a $3-wide spread: ~62% at the open, ~49%
# by 13:00, ~42% by the 14:00 cutoff. 30% stays reachable at any entry time;
# 50% is structurally impossible after midday, and a target that can't be hit
# isn't a target — the position just rides to the force-close instead.
TAKE_PROFIT_PCT = float(os.getenv("TRADING_TAKE_PROFIT_PCT", "30.0"))
# -20, measured rather than chosen: the bid-ask round trip alone is 5.2-5.8%
# of these positions and one median 5-minute bar moves an ITM 3-wide about
# 10%, so a -10% stop fires on ordinary noise. Per-window overrides in
# playbook.py widen this further where the volatility regime demands it.
STOP_LOSS_PCT = float(os.getenv("TRADING_STOP_LOSS_PCT", "-20.0"))

# THE SAME CONFIRMATION THE ORPHAN STOP GOT, ON THE PATH THE ENGINE USES FOR
# ITS OWN POSITIONS.
#
# 2026-09-15 fixed the orphan stop: it fired on one print and closed a QQQ
# spread that was +31% seven minutes later. That fix landed in orphans.py,
# which manages positions the engine did NOT open. Positions the engine opens
# itself exit through THIS file, and these stops had no confirmation at all --
# one cycle below the level and they sell.
#
# THE GAP WAS INVISIBLE because that whole session's positions were manual, so
# every stop in the log came from the orphan path and this one was never
# exercised. With MORNING_PUT and ITM_GRINDER enabled the engine opens its own
# again, and would have used the unfixed one.
#
# WORSE ON A RISK-OFF DAY: RISK_OFF_STOP_LOSS_PCT is -13%, tighter still, and
# fires whenever macro reads BAD -- 482 of that session's cycles.
STOP_CONFIRM_MINUTES = float(os.getenv("TRADING_STOP_CONFIRM_MINUTES", "1"))

# See the headline-read block in the indicator node. Cooldown, not a kill, so
# a raised quota recovers without a restart.
EMBED_COOLDOWN_S = float(os.getenv("TRADING_EMBED_COOLDOWN_S", "1800"))
_EMBED_DEAD_UNTIL = 0.0


def _stop_clock_key(position) -> str:
    return f"{position.underlying}|{position.long_strike:g}/{position.short_strike:g}|{position.opened_at}"


def _stop_confirmed(position, return_pct: float, stop_pct: float) -> bool:
    """Tick the stop clock; True when it has held for STOP_CONFIRM_MINUTES.

    Called on EVERY cycle with a position open, past the stop or not, so the
    clock sees recoveries (in a row: reset; total: paused). The clock lives in
    a file (exit_rules.ENGINE_CLOCK_PATH) because each cron cycle is a new
    process -- section 271. 0 disables: the first reading past the stop sells.
    """
    breaching = return_pct <= stop_pct
    if STOP_CONFIRM_MINUTES <= 0:
        return breaching
    key = _stop_clock_key(position)
    rec = XR.load_engine_clock(key)
    total = XR.stop_confirm_total()
    held = XR.stop_clock(rec, breaching, datetime.now(timezone.utc), total)
    XR.save_engine_clock(key, rec)
    if not breaching:
        return False
    # 10 s of slack, as in orphans.py: cycles land 55-65 s apart.
    if held >= STOP_CONFIRM_MINUTES - 10.0 / 60.0:
        return True
    logger.info(
        "%s is %+.1f%%, past the %+.1f%% stop, but only for %.1f of the %.0f "
        "minutes needed to confirm (%s) — holding.",
        position.underlying, return_pct, stop_pct, held, STOP_CONFIRM_MINUTES,
        "total minutes" if total else "in a row",
    )
    return False

# Macro risk-off thresholds. VIX is judged on both level and session move:
# a spike of this magnitude is treated as risk-off even from a low base.
VIX_LEVEL_MAX = float(os.getenv("TRADING_VIX_LEVEL_MAX", "22.0"))
VIX_SPIKE_PCT = float(os.getenv("TRADING_VIX_SPIKE_PCT", "10.0"))

# Crude's intraday move, in percent from the session open, that forces
# risk-off. 0 disables the term entirely, which is what it was until
# 2026-09-06 -- "fetched and REPORTED but does not gate anything yet".
# See the block beside the gates dict for the measurement this was added
# against, and section 112.
CRUDE_SPIKE_PCT = float(os.getenv("TRADING_CRUDE_SPIKE_PCT", "0"))

# 10-year Treasury yield, judged purely on intraday velocity. The Nasdaq-100
# is the longest-duration equity index, so its multiple moves inversely with
# real rates — a sharp yield spike is a direct headwind that neither VIX nor
# breadth necessarily shows. A typical session moves the 10Y 3-6bp; 8bp is a
# real move against a long tech position.
#
# One-sided on purpose. Rising yields hurt QQQ; falling yields are broadly
# supportive of it, and the flight-to-quality case where yields collapse in a
# crash arrives with a VIX spike that the gate above already catches.
#
# 4bp, not the 8bp this shipped with. Measured against a month of 5-minute
# history, the 10Y's intraday peak never exceeded 4.3bp on any session -- an
# 8bp gate could not fire and never did. The threshold was set from a guess
# about what a "real move" looks like on a daily chart, not from what the
# instrument actually does inside a session.
#
# 4bp is rare but real: 3 of 22 sessions reached it, and QQQ finished down on
# all three (-0.89%, -0.59%, -0.30%). Three days is far too small to call an
# edge -- it is enough to say the gate can now fire at all, which is the
# precondition for ever learning whether it should.
#
# IT HAS NEVER FIRED ON A TRADE. Re-tested 2026-08-25 against intraday ^TNX
# over 49 sessions and the 31 CLEAN morning entries inside them:
#
#     no yield gate          31 tr  35% win   -2.31/tr
#     skip when TNX >= +2bp  28 tr  36% win   -7.34/tr   (blocks 3)
#     skip when TNX >= +3bp  31 tr  35% win   -2.31/tr   (blocks 0)
#     skip when TNX >= +4bp  31 tr  35% win   -2.31/tr   (blocks 0)  <- live
#     skip when TNX >= +6bp  31 tr  35% win   -2.31/tr   (blocks 0)
#
# So the three sessions that reached 4bp never coincided with an entry, and
# the threshold is inert rather than protective. The one level that DOES
# block (2bp) makes the result worse, so the three trades it rejects were
# among the better ones.
#
# Left at 4.0 because inert costs nothing and the tail case it is aimed at --
# a genuine rate shock -- is not in a 49-session sample. Do NOT tighten it to
# 2bp on the strength of the paragraph above this one; that was measured and
# it loses.
#
# Crude was tested the same way and is NOT gated for the same reason, only
# worse: every threshold that blocks anything makes the result worse, and at
# +0.5% the ten entries it would reject average +0.15 a trade against -3.48
# for the twenty-six it keeps. It filters out the better half.
TNX_SPIKE_BPS = float(os.getenv("TRADING_TNX_SPIKE_BPS", "4.0"))

# Breadth is judged on level and trend alike. Expressed as a drop in net
# breadth ratio (advancers-minus-decliners over basket size) from its peak
# over the recent window: 0.40 is roughly a fifth of the basket flipping
# from advancing to declining inside half an hour — participation draining
# out of a tape that still prints positive.
BREADTH_COLLAPSE_RATIO = float(os.getenv("TRADING_BREADTH_COLLAPSE_RATIO", "0.40"))

# Whether the LLM verdict is one of the AND-terms in the macro gate.
#
# The other four terms are arithmetic on measured numbers -- breadth, VIX
# level, VIX velocity, yield velocity. This one is a language model reading
# headlines, and it is the term that has been binding:
#
#     2026-08-24   55 cycles passed all four objective terms,  0 went GOOD
#     2026-08-25   31 cycles passed all four objective terms, 11 went GOOD
#
# It is NOT uniformly negative -- 08-19 ran 67% GOOD and 08-21 74% -- so
# deleting it would be trading one unmeasured gate for another. And it cannot
# be swept: scripts/sweep.py's _session_state hardcodes market_sentiment to
# GOOD, so every parameter in this engine was measured with this gate wired
# open. Its contribution, in either direction, is unknown.
#
# SWITCHED OFF LIVE on 2026-08-25 (TRADING_MACRO_LLM_GATE=false in the
# droplet's .env.production). The default here stays "true" so a fresh
# checkout behaves as it always did; the deployed engine is the experiment.
#
# The argument for turning it off is not that it is bad -- it is that nobody
# knows. Every number in strategy_notes.txt was produced with this term wired
# open, so the deployed engine was strictly more restrictive than anything
# ever measured, by an unmeasured amount. Off, the two are the same engine.
#
# The four objective terms remain: breadth positive and not collapsing, VIX
# under 22, VIX velocity under 10%, yields under 4bp. What is given up is the
# headline read -- it refused on a Putin nuclear-doctrine story on 2026-08-25
# -- and that may well be worth something. macro_block_reason now records
# every refusal, so a few weeks of forward data answers it either way.
MACRO_LLM_GATE = os.getenv("TRADING_MACRO_LLM_GATE", "true").lower() == "true"

# The macro verdict had a model behind it until 2026-09-13. It does not now:
# the Claude call was removed at the operator's instruction and no grader has
# replaced it. The four objective terms -- breadth level and trend, VIX level
# and velocity, yield velocity -- are what the macro read consists of today.
#
# TRADING_MACRO_LLM_GATE stays in the code because the wiring is still there
# and a FinBERT read of the macro RSS tape would slot straight into it. With
# no grader configured the verdict is NOT_GRADED, which is inert while the
# gate is off and refusing while it is on.

# How long the headline read (RSS scrape + Voyage embedding + Claude verdict)
# is reused before being refreshed. The deterministic gates -- breadth, VIX,
# TNX -- always recompute, because those are the velocity signals that exist
# precisely to catch sudden change.
#
# This exists so the cycle interval and the macro cost can move independently.
# At a 1-minute cadence an uncached macro pass would mean ~390 Claude calls
# and 1,170 RSS fetches per session, for a qualitative read that does not
# meaningfully change minute to minute.
MACRO_REFRESH_MINUTES = float(os.getenv("TRADING_MACRO_REFRESH_MINUTES", "5"))

def _record_macro_reading(vix, tnx) -> None:
    """Persist the VIX and yield readings this cycle gated on.

    Best-effort: losing a reading is not worth failing a trading cycle over.
    """
    from models_pgdb.trading_models import MacroReading
    from config.db_pgrs import SessionLocal
    try:
        db = SessionLocal()
        try:
            db.add(MacroReading(
                vix_level=vix.level, vix_session_open=vix.session_open,
                vix_change_pct=vix.change_pct,
                tnx_level=tnx.level, tnx_session_open=tnx.session_open,
                tnx_change_bps=tnx.change_bps,
            ))
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.exception("Macro reading not recorded.")


def _read_macro_cache():
    """Last macro read, or None if absent or stale.

    Stored in Postgres rather than a module global. The global only worked
    because the in-app scheduler kept one process alive; under cron each run
    is a fresh process, so it never hit and every cycle paid for three RSS
    scrapes, two Voyage embeddings and a Claude call.
    """
    from datetime import timezone
    from models_pgdb.trading_models import MacroCache
    from config.db_pgrs import SessionLocal
    try:
        db = SessionLocal()
        try:
            row = db.query(MacroCache).filter(MacroCache.id == 1).first()
            if row is None or row.updated_at is None:
                return None
            age = (datetime.now(timezone.utc) - row.updated_at).total_seconds()
            if age >= MACRO_REFRESH_MINUTES * 60:
                return None
            return row.verdict, row.confidence, row.risk_factor
        finally:
            db.close()
    except Exception:
        logger.exception("Macro cache unreadable — falling back to a fresh read.")
        return None


def _write_macro_cache(verdict: str, confidence: float, risk_factor: str) -> None:
    from sqlalchemy import text as sqltext
    from sqlalchemy.sql import func as sqlfunc
    from models_pgdb.trading_models import MacroCache
    from config.db_pgrs import SessionLocal
    try:
        db = SessionLocal()
        try:
            row = db.query(MacroCache).filter(MacroCache.id == 1).first()
            if row is None:
                db.add(MacroCache(id=1, verdict=verdict, confidence=confidence,
                                  risk_factor=risk_factor, updated_at=sqlfunc.now()))
            else:
                row.verdict, row.confidence = verdict, confidence
                row.risk_factor, row.updated_at = risk_factor, sqlfunc.now()
            # HISTORY, not just the cache. MacroCache is ONE ROW, upserted --
            # every verdict the model has ever given overwrote the last, so
            # after weeks of running there was nothing to analyse and no way
            # to ask whether the macro read predicted anything. That is what
            # made the 5-minute cadence pure cost: the call was paid for and
            # the answer discarded. An append here is what turns the spend
            # into a dataset.
            db.execute(sqltext(
                "INSERT INTO trading_macro_verdicts "
                "(verdict, confidence, risk_factor, recorded_at) "
                "VALUES (:v, :c, :r, now())"),
                {"v": verdict, "c": confidence, "r": risk_factor})
            db.commit()
        finally:
            db.close()
    except Exception:
        # Non-fatal: a failed write just means the next cycle recomputes.
        logger.exception("Macro cache write failed.")

# Headline -> feed it arrived on, for the scrape just completed. A module
# global rather than a return value because _scrape_headlines() is called from
# one place and store_headlines() from another, and threading a second value
# through market_signals_agent would touch the cycle's hot path for a column
# that is observational.
_LAST_SOURCES: dict = {}

# Headline -> its real publication time, from the feed's own `published`
# field. Discarded until 2026-09-07, which made publication_date default to
# now() -- the moment of the SCRAPE, not of the story. Everything backfilled
# in one pass therefore landed on a single timestamp, and same-day filtering,
# which is the whole design of the sentiment read, was filtering on when we
# happened to look.
_LAST_PUBLISHED: dict = {}


# TWO SOURCES, BECAUSE THEY DO DIFFERENT JOBS.
#
# Polygon serves PER-TICKER news and cannot serve the macro tape. Measured
# 2026-09-12, both ways:
#
#     ticker=QQQ, 12 days    8 articles, every one an ETF comparison --
#                            "Should Schwab U.S. Large-Cap Growth ETF (SCHG)
#                            Be on Your Investing Radar?"
#     market-wide, 50 rows   0 matched any of the 114 MACRO_TERMS
#
# Which is the same finding symbol_news.py already records: QQQ is not a
# company, a ticker feed returns fund-comparison articles for it, and what
# moves it is rates, yields, oil, jobs and geopolitics. That is what
# MACRO_TERMS was built to match and it needs a general wire to match against.
#
# So: Polygon for the eleven single names, and these two feeds for the macro
# tape alone. No per-symbol RSS, no alias matching against a scrape -- those
# were deleted and stay deleted. This is the narrowest source that closes the
# gap, and without it TRADING_NEWS_DIRECTION is a switch that is on and does
# nothing, which is the failure mode this whole evening was spent removing.
#
# CHECK A FEED'S DATES, NOT ITS STATUS CODE. mw_marketpulse answered 200 for
# months while serving headlines a year old, so _feed_is_stale() below refuses
# a feed whose newest item is older than a day and says so.
MACRO_FEEDS = [
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
]
MACRO_FEED_ENTRIES = int(os.getenv("TRADING_MACRO_FEED_ENTRIES", "15"))
MACRO_FEED_MAX_AGE_H = int(os.getenv("TRADING_MACRO_FEED_MAX_AGE_H", "48"))
HEADLINE_LOOKBACK_HOURS = int(os.getenv("TRADING_HEADLINE_LOOKBACK_H", "24"))
HEADLINE_LIMIT = int(os.getenv("TRADING_HEADLINE_LIMIT", "120"))


def _tracked_symbols() -> list:
    """Names to pull per-symbol news for. The managed list, not the alias map,
    so a symbol the engine stops trading stops being fetched."""
    raw = os.getenv("TRADING_MANAGE_UNDERLYING", "") or ""
    syms = [s.strip().upper() for s in raw.split(",") if s.strip()]
    return syms[:20]


# ---------------------------------------------------------------------------
# Market sentiment agent
# ---------------------------------------------------------------------------


def macro_headlines() -> list:
    """The macro tape: (title, source, published) from the general wires.

    CALLED BY news_hourly.py ONLY, never from the trading cycle. The cycle
    reads the store; keeping network I/O out of the per-minute path is the
    same constraint that made Polygon hourly, and section 55 records what an
    unguarded call in that path cost: three cycles at the open with seven
    positions live.

    A STALE FEED IS REFUSED AND NAMED. mw_marketpulse answered 200, parsed
    cleanly and served July-2025 headlines for months; nothing logged because
    nothing errored. Freshness is the only check that would have caught it.
    """
    import calendar
    from datetime import datetime as _dt, timezone as _tz

    try:
        import feedparser
    except ImportError:
        logger.warning("feedparser missing — no macro headlines this sweep.")
        return []

    def _published(entry):
        for attr in ("published_parsed", "updated_parsed"):
            t = getattr(entry, attr, None)
            if t:
                try:
                    return _dt.fromtimestamp(calendar.timegm(t), tz=_tz.utc)
                except Exception:
                    pass
        return None

    out = []
    for url in MACRO_FEEDS:
        name = "MARKETWATCH" if "dowjones" in url else "CNBC"
        try:
            feed = feedparser.parse(url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s feed failed to parse: %s", name, exc)
            continue
        entries = list(feed.entries[:MACRO_FEED_ENTRIES])
        if not entries:
            logger.warning("%s returned no entries — treating as dead.", name)
            continue
        newest = max((p for p in (_published(e) for e in entries) if p), default=None)
        if newest is not None:
            age_h = (_dt.now(_tz.utc) - newest).total_seconds() / 3600.0
            if age_h > MACRO_FEED_MAX_AGE_H:
                logger.warning(
                    "%s newest item is %.0f hours old — feed is STALE, skipping. "
                    "This is the check mw_marketpulse needed.", name, age_h)
                continue
        for e in entries:
            title = getattr(e, "title", None)
            if title:
                out.append((title, name, _published(e)))
    return out


def _stored_headlines() -> List[str]:
    """Recent headlines READ FROM THE STORE, with no network call.

    scripts/news_hourly.py is the only fetcher: it pulls ticker-tagged
    articles from Polygon once an hour and writes them to
    market_news_vectors. This reads what that job stored.

    IT HAD TO STOP FETCHING, not merely change source. This is called inside
    the per-minute trading cycle, and Polygon's free tier allows five calls a
    minute across twelve tickers -- one cycle would exhaust it. The same
    constraint removes network I/O from the hot path, which section 55 records
    the cost of: three cycles lost at the open with seven positions live.

    WHAT DROPPING RSS BUYS. Articles arrive ticker-tagged, so the alias layer
    and every bug it produced goes with it: ALIASES["SNDK"] that could not see
    a sector story, SECTOR_TERMS that matched 0 of 236 headlines, and
    mw_marketpulse answering 200 for months while serving headlines a year
    old. A dead feed and a quiet news day were indistinguishable here; a
    Polygon 429 is logged by name.
    """
    _LAST_SOURCES.clear()
    _LAST_PUBLISHED.clear()
    out: List[str] = []
    try:
        import psycopg2

        dsn = (os.getenv("DATABASE_URL", "")
               .replace("postgresql+psycopg2://", "postgresql://")
               .replace("postgresql+asyncpg://", "postgresql://"))
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT headline_text, source, publication_date "
                "FROM market_news_vectors "
                "WHERE publication_date >= now() - make_interval(hours => %s) "
                "ORDER BY publication_date DESC LIMIT %s",
                (HEADLINE_LOOKBACK_HOURS, HEADLINE_LIMIT),
            )
            for text, source, published in cur.fetchall():
                out.append(text)
                if source:
                    _LAST_SOURCES[text] = source
                if published:
                    _LAST_PUBLISHED[text] = published
    except Exception:
        # Non-fatal, exactly as the scrape was: the cycle continues on the
        # objective macro terms, which is where the measured signal lives.
        logger.warning("Could not read stored headlines — continuing without them.",
                       exc_info=True)
    return out


async def market_signals_agent(state: TradingState) -> dict:
    from .vector_store import query_similar_headlines, store_headlines  # local import avoids a circular import with graph wiring

    # Guarded: on 2026-12-29 a Tradier 504 on this request killed a whole cycle, exit
    # checks included. A failed read records nothing and reads as not bullish.
    try:
        breadth = await fetch_market_breadth()
    except Exception as exc:
        logger.warning("Breadth fetch failed (%s) — continuing the cycle without it.", type(exc).__name__)
        breadth = None
    breadth_ok = breadth is not None
    if breadth_ok:
        breadth_trend = record_and_summarize(breadth)
    else:
        breadth = MarketBreadth(0.0, 0, 0, 0, 0)
        breadth_trend = BreadthTrend(0, 0, 0, 0, 0, 0, 0, 0)
    # Guarded like breadth above. Without VIX the halt cannot be judged, so there are no
    # new entries this cycle; exits never read it. Without the yield nothing is refused on it.
    try:
        vix = fetch_vix()
    except Exception as exc:
        logger.warning("VIX fetch failed (%s) — no new entries this cycle; exits still run.", type(exc).__name__)
        vix = None
    try:
        tnx = fetch_tnx()
    except Exception as exc:
        logger.warning("10Y fetch failed (%s) — continuing the cycle without it.", type(exc).__name__)
        tnx = None
    vix_ok, tnx_ok = vix is not None, tnx is not None
    if not vix_ok:
        vix = VixReading(level=0.0, session_open=0.0, change_pct=0.0)
    if not tnx_ok:
        tnx = TnxReading(level=0.0, session_open=0.0, change_bps=0.0)
    # Crude is fetched and REPORTED but does not gate anything yet. Every
    # other macro term here was threshold-tuned against measured outcomes;
    # this one has no such history, and wiring an untested input into the
    # sentiment that gates risk-off exits would change live behaviour on a
    # guess. Logged now so a threshold can be set from our own data.
    try:
        oil = fetch_oil()
    except Exception:
        logger.exception('Crude fetch failed — continuing without it.')
        oil = None
    if vix_ok and tnx_ok:
        _record_macro_reading(vix, tnx)
    # The headline read is the expensive half of this agent and the half that
    # does not change minute to minute, so it is refreshed on its own clock.
    now = datetime.now(ZoneInfo("America/New_York"))
    cached = _read_macro_cache()
    cache_fresh = cached is not None

    headlines: List[str] = []
    similar_past_headlines: List[str] = []
    if not cache_fresh:
        # GUARDED, like the crude fetch above and every other network call in
        # this agent -- because on 2026-09-03 this one was not.
        #
        #   09:30  ERROR cycle failed
        #   anthropic.OverloadedError: 529 - overloaded_error
        #     nodes.py:1460 market_signals_agent
        #     vector_store.py:82 query_similar_headlines
        #
        # The exception propagated out of the LangGraph node, through
        # run_trading_cycle, and killed three whole cycles at the open: no
        # indicators, no exit checks, no orphan review, on a morning with
        # seven live positions. A HEADLINE LOOKUP TOOK DOWN EXECUTION.
        #
        # This half of the agent is observational -- it feeds a sentiment
        # verdict whose LLM gate is off by default (TRADING_MACRO_LLM_GATE),
        # and the objective terms below decide the macro read regardless.
        # Losing it costs context; losing the cycle costs the stop.
        #
        # Degrades to no headlines rather than no cycle. The verdict then
        # rests on breadth, VIX and yields, which is where the evidence in
        # this file says the signal actually lives.
        # AND IT LATCHES, because degrading gracefully once a minute is still
        # once a minute. Voyage's free tier allows 3 requests a minute; this
        # block makes two per cycle and news_hourly embeds its corpus on top,
        # so the quota is structurally unreachable and every refusal arrived
        # as a full traceback: 71 of them in one session, burying the four
        # lines that actually mattered.
        #
        # The retry could never succeed either. A rate limit that is a
        # PLAN limit does not clear in sixty seconds, so the call was paying
        # latency on every cycle to be refused again.
        #
        # So: one warning, then quiet for EMBED_COOLDOWN_S. The read is
        # observational -- the comment above says the objective terms decide
        # the macro verdict regardless -- so standing it down costs context
        # and nothing else. It re-arms on its own rather than needing a
        # restart, which matters if the quota is ever raised mid-session.
        global _EMBED_DEAD_UNTIL
        if time.time() < _EMBED_DEAD_UNTIL:
            headlines, similar_past_headlines = [], []
        else:
            try:
                headlines = _stored_headlines()
                embeddings = VoyageEmbeddings()
                if headlines:
                    await store_headlines(headlines, embeddings)
                similar_past_headlines = (
                    await query_similar_headlines(headlines, embeddings, top_k=3)
                    if headlines else []
                )
            except Exception as exc:
                _EMBED_DEAD_UNTIL = time.time() + EMBED_COOLDOWN_S
                logger.warning(
                    "Headline read failed (%s) — standing it down for %.0f "
                    "minutes and continuing on the objective macro terms. "
                    "The cycle is NOT abandoned.",
                    type(exc).__name__, EMBED_COOLDOWN_S / 60.0,
                )
                headlines, similar_past_headlines = [], []

    # $TICKQ is intentionally not used — confirmed live against both Tradier
    # sandbox and production that this symbol doesn't exist in their catalog,
    # and there's no honest free approximation for a real tick index (needs
    # tick-by-tick trade data no snapshot-quote API provides). The
    # Institutional Divergence Filter that depended on it is dropped for now.
    # $ADDQ is self-computed from NASDAQ_BREADTH_BASKET (see data_feed.py):
    # net advancers/decliners > 0 (more names advancing than declining) is
    # bullish breadth, <= 0 is bearish. That level check is necessary but not
    # sufficient — breadth that peaked at +45 and has bled down to +3 still
    # satisfies it while describing a market losing participation by the
    # minute, so a drawdown check against the recent window's peak runs
    # alongside it (see breadth_history.py for why breadth needs persistence
    # to know this and VIX doesn't, and why the window is rolling rather than
    # session-anchored).
    breadth_is_collapsing = breadth_trend.drawdown_from_recent_peak <= -BREADTH_COLLAPSE_RATIO
    breadth_is_bullish = breadth.addq > 0 and not breadth_is_collapsing

    if breadth_is_collapsing:
        logger.warning(
            "Breadth collapsing: net ratio %.2f, down %.2f from the recent peak of %.2f (%d readings today) — forcing risk-off.",
            breadth_trend.net_ratio, breadth_trend.drawdown_from_recent_peak,
            breadth_trend.recent_peak_ratio, breadth_trend.reading_count,
        )

    # THE MACRO LLM CALL IS GONE (2026-09-13), at the operator's instruction.
    # The prompt below is kept because it documents exactly what the four
    # objective terms are being asked to stand in for, and because a FinBERT
    # read of the macro tape would answer the same question.
    prompt = (
        "You are a macro risk classifier for a same-day QQQ options trading system. "
        "Classify today's market risk as GOOD (safe to hold/enter a bullish position) or BAD (risk-off).\n\n"
        f"Nasdaq breadth (self-computed from a {breadth.basket_size}-stock basket): "
        f"{breadth.advancers} advancing, {breadth.decliners} declining, {breadth.unchanged} unchanged "
        f"(net {breadth.addq:+.0f})\n"
        + (
            f"Breadth trend today: net ratio {breadth_trend.net_ratio:+.2f}, "
            f"{breadth_trend.change_from_open:+.2f} from the open, "
            f"{breadth_trend.drawdown_from_session_peak:+.2f} from today's peak, "
            f"{breadth_trend.drawdown_from_recent_peak:+.2f} from the last "
            f"{RECENT_WINDOW_MINUTES:.0f} minutes' peak "
            f"(across {breadth_trend.reading_count} readings). A large drop from today's peak "
            f"with only a small recent drop is a slow all-day bleed rather than a sudden break.\n"
            if breadth_trend.has_history
            else "Breadth trend today: first reading of the session — no trend yet\n"
        )
        + f"CBOE Volatility Index (VIX): {vix.level:.2f} "
        + f"({vix.change_pct:+.1f}% from today's open of {vix.session_open:.2f})\n\n"
        f"Today's headlines:\n" + "\n".join(f"- {h}" for h in headlines[:20]) + "\n\n"
        + (
            "Similar historical headlines and what followed (for context):\n"
            + "\n".join(f"- {h}" for h in similar_past_headlines)
            if similar_past_headlines else ""
        )
    )
    if cache_fresh:
        llm_verdict, llm_confidence, llm_risk_factor = cached
    else:
        # The SECOND unguarded Anthropic call in this agent, and the same
        # failure as the headline lookup above: a 529 here propagated out of
        # the node and killed the cycle on 2026-09-03.
        #
        # Degrades to BAD, not GOOD, and that choice is deliberate. Line ~1600
        # reads `llm_verdict == "GOOD" or not MACRO_LLM_GATE`, so with the gate
        # OFF -- its deployed state -- the value is inert and this costs
        # nothing. With the gate ON, an unknown macro read must not be allowed
        # to PERMIT a bullish entry: refusing on an outage is recoverable,
        # entering on one is not. BAD is therefore safe in both configurations,
        # which is the property worth having in a fallback nobody will
        # re-examine for months.
        #
        # Not cached either: _write_macro_cache would persist a verdict the
        # model never gave and suppress the retry for the cache's whole life.
        # NOT GRADED, AND NOT WRITTEN. The model that produced this verdict
        # was removed; nothing has replaced it yet. The four objective terms
        # below -- breadth level, breadth trend, VIX level, VIX velocity,
        # yield velocity -- carry the macro read on their own, which is the
        # configuration the engine has actually been running since
        # TRADING_MACRO_LLM_GATE was switched off on 2026-08-25.
        #
        # WHY NOT KEEP DEGRADING TO BAD. That fallback was correct while the
        # call existed and could fail transiently: with the gate ON an unknown
        # macro read must not PERMIT a bullish entry. But there is no call to
        # fail now, so "BAD" would no longer mean "the model is down", it
        # would be a permanent fabricated verdict written to
        # trading_macro_verdicts every hour -- and macro_outcome.py measures
        # that table. A dead API key was already doing this: every cycle since
        # the key expired logged "treating as BAD" and recorded it.
        #
        # NOT_GRADED is inert at line ~1600 the same way BAD is while the gate
        # is off. If TRADING_MACRO_LLM_GATE is ever switched back on with no
        # grader wired in, it refuses rather than permits -- the same safe
        # direction, without the fabricated data.
        llm_verdict, llm_confidence = "NOT_GRADED", 0.0
        llm_risk_factor = "no macro grader configured"

    # VIX is gated on level *and* velocity — a sharp intraday spike is
    # risk-off even when the absolute level is still under the ceiling,
    # which is exactly the mid-session regime change a level-only check
    # sleeps through.
    # Direction is recorded in both directions. The gate below only fires on
    # yields RISING, which is the equity-negative case and the one that was
    # threshold-tuned -- but falling yields are a real tailwind for a
    # long-duration index and were previously not visible anywhere in the log.
    yields_direction = (
        "RISING" if tnx.change_bps >= TNX_SPIKE_BPS
        else "FALLING" if tnx.change_bps <= -TNX_SPIKE_BPS
        else "FLAT"
    ) if tnx_ok else "UNKNOWN"
    if oil is not None:
        logger.info(
            "Macro watch — crude %.2f (%+.2f%% from open), 10Y %.3f%% (%+.1fbp, %s), VIX %.2f (%+.2f%%).",
            oil.level, oil.change_pct, tnx.level, tnx.change_bps, yields_direction,
            vix.level, vix.change_pct,
        )

    yields_spiking = tnx.change_bps >= TNX_SPIKE_BPS
    if yields_spiking:
        logger.warning(
            "Yields spiking: 10Y at %.3f%%, %+.1fbp from today's open of %.3f%% — forcing risk-off.",
            tnx.level, tnx.change_bps, tnx.session_open,
        )

    # Each term named, so the log records WHICH one refused rather than only
    # that something did.
    #
    # This was inferred by elimination on 2026-08-25 and should not have had
    # to be. Over 08-24 and 08-25, cycles where every objective term passed
    # -- breadth positive, not collapsing, yields quiet, VIX 15.7 against a
    # 22.0 ceiling and -0.76% against a 10% spike limit:
    #
    #     2026-08-24   55 such cycles,  0 GOOD   (100% refused)
    #     2026-08-25   31 such cycles, 11 GOOD   ( 65% refused)
    #
    # By elimination the LLM verdict refused all 55 on a day QQQ rose $6.50
    # off its low. That is a real finding and it took a database query and a
    # process of elimination to reach. One field makes it readable.
    # CRUDE, added 2026-09-06 at the account owner's direction and knowingly
    # against the only measurement of it. sweep.py macro bucketed the engine's
    # own daily P&L by each macro input at the decision, 60 sessions:
    #
    #     crude by 10:15  n=49   down -7.94/day   flat +16.61/day   up -2.15/day
    #     crude by 13:30  n=49   down +3.00/day   flat +26.12/day   up -21.40/day
    #
    # The MIDDLE bucket is best on both rows, which is the signature of noise
    # rather than a directional effect, and ~17 sessions a bucket cannot carry
    # a live gate either way. Rising crude IS the worst bucket by 13:30, which
    # is the reading this gate acts on; it is not the worst by 10:15.
    #
    # Set TRADING_CRUDE_SPIKE_PCT=0 to disable without a deploy. Recorded here
    # so that when this is re-examined the evidence it was added against is
    # beside it, not in a commit message nobody will find.
    crude_spiking = (
        oil is not None and CRUDE_SPIKE_PCT > 0 and oil.change_pct >= CRUDE_SPIKE_PCT
    )
    if crude_spiking:
        logger.warning(
            "Crude spiking: %.2f, %+.2f%% from today's open — forcing risk-off.",
            oil.level, oil.change_pct,
        )

    gates = {
        "breadth": breadth_is_bullish,
        "vix_level": VIX_LEVEL_MAX <= 0 or (vix_ok and vix.level < VIX_LEVEL_MAX),
        "vix_spike": vix_ok and vix.change_pct < VIX_SPIKE_PCT,
        "yields": not yields_spiking,
        "crude": not crude_spiking,
        "llm": llm_verdict == "GOOD" or not MACRO_LLM_GATE,
    }
    failed = [name for name, ok in gates.items() if not ok]
    sentiment = "GOOD" if not failed else "BAD"
    if failed:
        logger.info("Macro BAD — refused by: %s", ", ".join(failed))

    # BAD means "unsafe to be LONG" — collapsing breadth, spiking fear,
    # rising yields. Every one of those is a reason a bear put spread should
    # work, so gating short entries on GOOD refused the trade the conditions
    # were actually calling for. Direction gating now lives on the entry side;
    # this flag stays bullish-framed because that is what it measures.
    #
    # A separate halt covers conditions unsafe in EITHER direction. VIX above
    # its ceiling is genuine disorder — wide quotes and gap risk hurt a short
    # spread as much as a long one — as distinct from the velocity terms,
    # which are directional.
    halt = VIX_LEVEL_MAX > 0 and (not vix_ok or vix.level >= VIX_LEVEL_MAX)
    if halt and vix_ok:
        logger.warning(
            "Macro halt: VIX at %.2f is at or above the %.1f ceiling — no entries in either direction.",
            vix.level, VIX_LEVEL_MAX,
        )

    # No breadth keys at all after a failed read: zeros would look like a flat market.
    readings = {} if not breadth_ok else {
        # The breadth that just gated this decision, as numbers rather than as
        # a sentence. Both gates below read these, and neither could be
        # re-examined afterwards while the values were discarded.
        "breadth_addq": float(breadth.addq),
        "breadth_advancers": int(breadth.advancers),
        "breadth_decliners": int(breadth.decliners),
        "breadth_basket": int(breadth.basket_size),
        "breadth_net_ratio": round(breadth_trend.net_ratio, 4),
        **({"breadth_ratio_ago": round(breadth_trend.ratio_ago, 4)}
           if breadth_trend.ratio_ago is not None else {}),
        "breadth_drawdown": round(breadth_trend.drawdown_from_recent_peak, 4),
        "breadth_collapsing": bool(breadth_is_collapsing),
    }
    return {
        **readings,
        "market_sentiment": sentiment,
        # Which AND-term refused, comma-joined, empty when GOOD. The whole
        # point is that "BAD" on its own is unactionable: breadth turning
        # negative and a headline model disliking the tape are different
        # facts with different fixes.
        "macro_block_reason": ",".join(failed),
        "macro_halt": halt,
        "breadth_unavailable": not breadth_ok,
        # 3. Previously generated and discarded every cycle. Logged now so a
        # sentiment flip can be explained after the fact instead of guessed at.
        "macro_confidence": llm_confidence,
        "macro_risk_factor": llm_risk_factor,
        # Watched and recorded, not yet gating — see the fetch above.
        "oil_level": round(oil.level, 2) if oil else 0.0,
        "oil_change_pct": round(oil.change_pct, 2) if oil else 0.0,
        # Left out after a failed read: a missing yield refuses nothing (macro_refusal).
        **({"tnx_level": round(tnx.level, 3), "tnx_change_bps": round(tnx.change_bps, 1)} if tnx_ok else {}),
        "yields_direction": yields_direction,
    }


# ---------------------------------------------------------------------------
# Execution risk agent (deterministic rule engine)
# ---------------------------------------------------------------------------


def _is_within_opening_warmup() -> bool:
    """No new entries in the first minutes after the bell.

    The opening auction and the rebalancing that follows it produce whipsaws
    that aren't a trend — the indicators will happily read a direction from
    them, and the engine has no way to tell that reading apart from a real
    one. Waiting for the range to establish costs a few minutes of a session
    the engine mostly sits out anyway.

    Only entries wait. An already-open position is still managed from the
    first cycle, because a stop that ignores the first 15 minutes is worse
    than no stop.
    """
    now_est = datetime.now(ZoneInfo("America/New_York"))
    return (now_est.hour, now_est.minute) < (MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE + WARMUP_MINUTES)


# On a half day the session ends at 13:00, hours before the configured cutoff.
EARLY_CLOSE_BUFFER_MINUTES = 15


def is_past_force_close(hour: int = None, minute: int = None, now: "datetime | None" = None) -> bool:
    """Hard close-out cutoff, independent of P&L — QQQ options expire at
    today's close, so any open spread must be flattened before then rather
    than allowed to ride into expiration (assignment/pin risk on the short
    leg, and an OTM long leg simply expires worthless).

    15:30 rather than 15:45. The final half hour is driven by market-on-close
    imbalances, gamma risk peaks and quotes widen, so a 50-cent wiggle can
    erase a large open gain in seconds. That matters much more now that
    trailing exits let winners run instead of booking at a fixed target —
    there is more open profit to protect."""
    hour = FORCE_CLOSE_HOUR if hour is None else hour
    minute = FORCE_CLOSE_MINUTE if minute is None else minute
    now_est = now or datetime.now(ZoneInfo("America/New_York"))
    close = market_calendar.close_time_for(now_est.date())
    early = close.hour * 60 + close.minute - EARLY_CLOSE_BUFFER_MINUTES      # 15:45 on an ordinary day
    cutoff = hour * 60 + minute
    if close < market_calendar.REGULAR_CLOSE:
        cutoff = min(cutoff, early)
    return now_est.hour * 60 + now_est.minute >= cutoff


def _qqq_news_verdict() -> "str | None":
    """Today's QQQ macro news verdict from news_verdicts (cached a minute)."""
    import time as _t
    now = _t.time()
    if _news_cache.get("at", 0) > now - 60:
        return _news_cache.get("v")
    v = None
    try:
        import psycopg2
        from .symbol_news import _dsn
        with psycopg2.connect(_dsn()) as conn, conn.cursor() as cur:
            cur.execute("SELECT verdict FROM news_verdicts WHERE symbol='QQQ' "
                        "AND trading_day=%s", (datetime.now(NY).date(),))
            row = cur.fetchone()
            v = (row[0] or "").upper() if row else None
    except Exception:
        logger.warning("QQQ news verdict unreadable -- the macro gate ignores news.", exc_info=True)
    _news_cache.update(at=now, v=v)
    return v


def entry_touch(tb: "dict | None") -> "str | None":
    """Which side a read of the band/EMA signals asks for: 'LOWER' (call), 'UPPER' (put) or None."""
    if not tb:
        return None
    if BAND_TOUCH_SLOPE_MODE:
        return tb.get("slope_signal")
    if not BAND_TOUCH_EMA_MODE:
        return tb.get("touch")
    sig = {"CALL": "LOWER", "PUT": "UPPER"}.get(tb.get("ema_signal"))
    if BAND_TOUCH_CALLS_ON_FADE:
        return "UPPER" if sig == "UPPER" else ("LOWER" if tb.get("touch") == "LOWER" else None)
    return sig


def addq_ratio(state: dict) -> "float | None":
    """Net advancers over the basket, -1..+1, or None when the reading is missing."""
    # breadth_net_ratio is in the TradingState schema (addq / basket size); a key outside the
    # schema is dropped by the graph, which silently turned this gate off.
    r = state.get("breadth_net_ratio")
    return None if r is None else float(r)


def addq_refusal(bullish: bool, state: dict) -> "str | None":
    """No put while breadth is net positive, no call while it is net negative (0 = off)."""
    lvl = BAND_TOUCH_ADDQ_LEVEL
    r = addq_ratio(state)
    if r is not None and BAND_TOUCH_ADDQ_SLOPE_MINUTES > 0:
        ago = state.get("breadth_ratio_ago")
        if ago is None:
            return f"ADDQ direction unknown: under {BAND_TOUCH_ADDQ_SLOPE_MINUTES:g} min of readings"
        d = r - float(ago)
        if bullish and d <= BAND_TOUCH_ADDQ_SLOPE_MIN:
            return f"ADDQ {d:+.2f} over {BAND_TOUCH_ADDQ_SLOPE_MINUTES:g} min is not rising: no call"
        if not bullish and d >= -BAND_TOUCH_ADDQ_SLOPE_MIN:
            return f"ADDQ {d:+.2f} over {BAND_TOUCH_ADDQ_SLOPE_MINUTES:g} min is not falling: no put"
    if r is not None and BAND_TOUCH_ADDQ_ENTRY_MIN > 0:
        m = BAND_TOUCH_ADDQ_ENTRY_MIN
        if bullish and r < m:
            return f"ADDQ {r:+.2f} is under +{m:g}: breadth is not bullish enough, no call"
        if not bullish and r > -m:
            return f"ADDQ {r:+.2f} is over -{m:g}: breadth is not bearish enough, no put"
    if lvl <= 0 or r is None:
        return None
    if bullish and r < -lvl:
        return f"ADDQ {r:+.2f} is below -{lvl:g}: breadth is net negative, no call"
    if not bullish and r > lvl:
        return f"ADDQ {r:+.2f} is above +{lvl:g}: breadth is net positive, no put"
    return None


def macro_refusal(bullish: bool, state: dict) -> "str | None":
    """Why the macro gate refuses this touch, or None (section 269).

    Calls: 10Y not up > MACRO_YIELD_BPS, crude not up > MACRO_OIL_PCT, news not
    bearish. Puts: the mirror. A missing reading does not block."""
    if not BAND_TOUCH_MACRO_GATE:
        return None
    bps, oil = state.get("tnx_change_bps"), state.get("oil_change_pct")
    news = _qqq_news_verdict()
    y, o = BAND_TOUCH_MACRO_YIELD_BPS, BAND_TOUCH_MACRO_OIL_PCT
    if bullish:
        if bps is not None and float(bps) > y:
            return f"macro gate: 10Y up {float(bps):+.1f}bp (> {y:g}bp) -- no call."
        if oil is not None and float(oil) > o:
            return f"macro gate: crude up {float(oil):+.2f}% (> {o:g}%) -- no call."
        if news in _NEWS_BEARISH:
            return f"macro gate: QQQ macro news {news} -- no call."
    else:
        if bps is not None and float(bps) < -y:
            return f"macro gate: 10Y down {float(bps):+.1f}bp (< -{y:g}bp) -- no put."
        if oil is not None and float(oil) < -o:
            return f"macro gate: crude down {float(oil):+.2f}% (< -{o:g}%) -- no put."
        if news in _NEWS_BULLISH:
            return f"macro gate: QQQ macro news {news} -- no put."
    return None


def macd_refusal(bullish: bool, band: "dict | None") -> "str | None":
    """Why the MACD check refuses this touch, or None (section 269)."""
    if not BAND_TOUCH_MACD_CHECK or not band or band.get("macd_hist") is None:
        return None
    h, p = band["macd_hist"], band["macd_hist_prev"]
    if bullish and not h > p:
        return f"MACD check: 1-min histogram {h:+.3f} not rising (was {p:+.3f}) -- no call yet."
    if not bullish and not h < p:
        return f"MACD check: 1-min histogram {h:+.3f} not falling (was {p:+.3f}) -- no put yet."
    return None


def trend_refusal(bullish: bool, band: "dict | None") -> "str | None":
    """Why the trend check refuses this touch, or None (section 268)."""
    # The plain EMA9 turn entry is counter-trend by design, so the SMA check would block every
    # entry; the regime modes already trade with the trend and keep the longer-window check.
    if (BAND_TOUCH_EMA_MODE and not BAND_TOUCH_EMA_REGIME) or not BAND_TOUCH_TREND_CHECK or not band or band.get("slope") is None:
        return None
    if BAND_TOUCH_EMA_MODE and BAND_TOUCH_CALLS_ON_FADE and not bullish:
        return None          # the regime put already trades with the trend; the check guards the fade call
    sl = band["slope"]
    if not bullish and sl > BAND_TOUCH_TREND_MIN:
        return (f"trend check: the 20-SMA rose ${sl:.2f} in {BAND_TOUCH_TREND_BARS} min "
                f"(> ${BAND_TOUCH_TREND_MIN:.2f}) -- no put against a rising market.")
    if bullish and sl < -BAND_TOUCH_TREND_MIN:
        return (f"trend check: the 20-SMA fell ${-sl:.2f} in {BAND_TOUCH_TREND_BARS} min "
                f"(> ${BAND_TOUCH_TREND_MIN:.2f}) -- no call against a falling market.")
    return None


def _touch_target_hit(position, band: "dict | None") -> bool:
    """QQQ back at the 1-minute 20-SMA, on the side the trade was opened for."""
    if not band:
        return False
    if position.strategy == BULL_CALL_SPREAD:
        return band["spot"] >= band["mid"]
    if position.strategy == BEAR_PUT_SPREAD:
        return band["spot"] <= band["mid"]
    return False


def _orb_exit(position, band: dict, return_pct: float) -> "str | None":
    """Exit reason for a live ORB position, or None. Structural stop first, then the 9-EMA cut at any return."""
    if (getattr(position, "playbook", "") or "").startswith(("PULLBACK9", "SQUEEZE")):
        return None                                   # percentage exits and force close only
    call = position.strategy == BULL_CALL_SPREAD
    st = orb_live.load_state(datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d"))
    if st.get("stop") is not None and orb_live.structural_stop_hit(call, float(band["spot"]), float(st["stop"])):
        return "ORB_STOP"
    if orb_live.ema9_cut_on() and band.get("ema9") is not None and XR.ema9_cut(call, band["last_close"], band["ema9"], return_pct, -1e9):
        return "ORB_EMA9_CUT"
    return None


def _orb_entry(broker, now, in_warmup: bool, halt: bool) -> "tuple | None":
    """Open the live ORB candidate if every guard passes. Returns (action, playbook) or None. Never raises."""
    try:
        if in_warmup or halt or broker.get_open_position() is not None or not tradier_orders.LIVE_ORDERS:
            return None
        cand = orb_live.candidate(now)
        if cand is None:
            return None
        live = orb_live.load_state(cand["day"])
        live.update(attempted=True, count=live.get("count", 0) + 1, call=cand["call"], stop=cand["stop"], entry_spot=cand["entry_spot"], bar=cand["bar"], opened=now.isoformat())
        orb_live.save_state(live)                       # one attempt a day, even if sizing refuses it
        eq = current_equity(POSITION_BUDGET)
        if eq.halted:
            logger.info("ORB live: daily-loss halt active — no entry.")
            return None
        bullish = cand["call"]
        playbook = cand.get("playbook", orb_live.PLAYBOOK)
        strategy = BULL_CALL_SPREAD if bullish else BEAR_PUT_SPREAD
        spot = float(fetch_qqq_spot())
        atm = round_to_strike(spot)
        long_strike = atm
        short_strike = atm + orb_live.width() if bullish else atm - orb_live.width()
        net_debit = fill_price(estimate_spread_value(strategy, long_strike, short_strike, spot), "buy")
        try:
            market = chain_vertical(fetch_option_chain(), option_type_for(strategy), long_strike, short_strike)
            if market is not None and market["ask"] > 0:
                net_debit = market["ask"]
        except Exception:
            logger.exception("ORB live: chain fetch failed — pricing from the model.")
        if net_debit > orb_live.max_debit():
            logger.info("ORB live: the %.0f/%.0f spread asks $%.2f, above the $%.2f cap — no entry.",
                        long_strike, short_strike, net_debit, orb_live.max_debit())
            return None
        wanted = pullback9.contracts() if playbook == pullback9.PLAYBOOK else 1
        quantity = cap_to_buying_power(wanted, net_debit * 100)
        if quantity < 1:
            logger.info("ORB live: buying power does not cover one $%.0f spread — no entry.", net_debit * 100)
            return None
        logger.info("Live entry [%s]: %s %.0f/%.0f x%d at $%.2f (stop level %s, signal bar %s).",
                    playbook, "BULL" if bullish else "BEAR", long_strike, short_strike, quantity, net_debit, cand["stop"], cand["bar"])
        if bullish:
            broker.place_bull_call_spread("QQQ", quantity, long_strike, short_strike, net_debit, playbook)
            return "BUY_CALL_SPREAD", playbook
        broker.place_bear_put_spread("QQQ", quantity, long_strike, short_strike, net_debit, playbook)
        return "BUY_PUT_SPREAD", playbook
    except Exception:
        logger.exception("ORB live entry failed — no entry.")
        return None


def _squeeze_entry(broker, now, in_warmup: bool, halt: bool) -> "tuple | None":
    """Open the live squeeze trade if every guard passes. Returns (action, playbook) or None. Never raises."""
    try:
        if not squeeze_live.enabled() or in_warmup or halt or broker.get_open_position() is not None \
                or not tradier_orders.LIVE_ORDERS:
            return None
        cand = squeeze_live.candidate(now)
        if cand is None:
            return None
        squeeze_live.mark_tried(cand["day"], cand["bar"])
        if current_equity(POSITION_BUDGET).halted:
            logger.info("Squeeze live: daily-loss halt active — no entry.")
            return None
        bullish = cand["call"]
        strategy = BULL_CALL_SPREAD if bullish else BEAR_PUT_SPREAD
        spot = float(fetch_qqq_spot())
        long_strike = round_to_strike(spot)
        short_strike = long_strike + squeeze_live.WIDTH if bullish else long_strike - squeeze_live.WIDTH
        net_debit = fill_price(estimate_spread_value(strategy, long_strike, short_strike, spot), "buy")
        try:
            market = chain_vertical(fetch_option_chain(), option_type_for(strategy), long_strike, short_strike)
            if market is not None and market["ask"] > 0:
                net_debit = market["ask"]
        except Exception:
            logger.exception("Squeeze live: chain fetch failed — pricing from the model.")
        if net_debit > orb_live.max_debit():
            logger.info("Squeeze live: the %.0f/%.0f spread asks $%.2f, above the $%.2f cap — no entry.",
                        long_strike, short_strike, net_debit, orb_live.max_debit())
            return None
        quantity = cap_to_buying_power(squeeze_live.contracts(), net_debit * 100)
        if quantity < 1:
            logger.info("Squeeze live: buying power does not cover one $%.0f spread — no entry.", net_debit * 100)
            return None
        logger.info("Live entry [%s]: %s %.0f/%.0f x%d at $%.2f (signal bar %s).", squeeze_live.PLAYBOOK,
                    "BULL" if bullish else "BEAR", long_strike, short_strike, quantity, net_debit, cand["bar"])
        if bullish:
            broker.place_bull_call_spread("QQQ", quantity, long_strike, short_strike, net_debit, squeeze_live.PLAYBOOK)
            return "BUY_CALL_SPREAD", squeeze_live.PLAYBOOK
        broker.place_bear_put_spread("QQQ", quantity, long_strike, short_strike, net_debit, squeeze_live.PLAYBOOK)
        return "BUY_PUT_SPREAD", squeeze_live.PLAYBOOK
    except Exception:
        logger.exception("Squeeze live entry failed — no entry.")
        return None


def _pdhl_exit(position, band: dict) -> "str | None":
    """Exit reason for a live PDHL position, or None: the underlying stop only."""
    call = position.strategy == BULL_CALL_SPREAD
    st = pdhl_live.load_state(datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d"))
    if st.get("stop") is not None and pdhl_live.stop_hit(call, float(band["spot"]), float(st["stop"])):
        return "PDHL_STOP"
    return None


def _pdhl_entry(broker, now, in_warmup: bool, halt: bool) -> "tuple | None":
    """Open the live PDHL candidate if every guard passes. Returns (action, playbook) or None. Never raises."""
    try:
        if in_warmup or halt or broker.get_open_position() is not None or not tradier_orders.LIVE_ORDERS:
            return None
        cand = pdhl_live.candidate(now)
        if cand is None:
            return None
        live = pdhl_live.load_state(cand["day"])
        live.update(attempted=True, call=cand["call"], stop=cand["stop"], entry_spot=cand["entry_spot"], bar=cand["bar"])
        pdhl_live.save_state(live)                      # one attempt a day, even if a guard refuses it
        eq = current_equity(POSITION_BUDGET)
        if eq.halted:
            logger.info("PDHL live: daily-loss halt active — no entry.")
            return None
        bullish = cand["call"]
        strategy = BULL_CALL_SPREAD if bullish else BEAR_PUT_SPREAD
        spot = float(fetch_qqq_spot())
        if abs(spot - cand["entry_spot"]) > pdhl_live.MAX_DRIFT_ATR * cand["atr10"]:
            logger.info("PDHL live: QQQ %.2f is more than %.2f from the signal close %.2f — not chasing.",
                        spot, pdhl_live.MAX_DRIFT_ATR * cand["atr10"], cand["entry_spot"])
            return None
        atm = round_to_strike(spot)
        long_strike = atm
        short_strike = atm + pdhl_live.width() if bullish else atm - pdhl_live.width()
        net_debit = fill_price(estimate_spread_value(strategy, long_strike, short_strike, spot), "buy")
        try:
            market = chain_vertical(fetch_option_chain(), option_type_for(strategy), long_strike, short_strike)
            if market is not None and market["ask"] > 0:
                net_debit = market["ask"]
        except Exception:
            logger.exception("PDHL live: chain fetch failed — pricing from the model.")
        if net_debit > pdhl_live.max_debit():
            logger.info("PDHL live: the %.0f/%.0f spread asks $%.2f, above the $%.2f cap — no entry.",
                        long_strike, short_strike, net_debit, pdhl_live.max_debit())
            return None
        if cap_to_buying_power(1, net_debit * 100) < 1:
            logger.info("PDHL live: buying power does not cover one $%.0f spread — no entry.", net_debit * 100)
            return None
        logger.info("PDHL live: entering %s %.0f/%.0f x1 at $%.2f (stop level %.2f, signal bar %s).",
                    "BULL" if bullish else "BEAR", long_strike, short_strike, net_debit, cand["stop"], cand["bar"])
        if bullish:
            broker.place_bull_call_spread("QQQ", 1, long_strike, short_strike, net_debit, pdhl_live.PLAYBOOK)
            return "BUY_CALL_SPREAD", pdhl_live.PLAYBOOK
        broker.place_bear_put_spread("QQQ", 1, long_strike, short_strike, net_debit, pdhl_live.PLAYBOOK)
        return "BUY_PUT_SPREAD", pdhl_live.PLAYBOOK
    except Exception:
        logger.exception("PDHL live entry failed — no entry.")
        return None


def shown_take_profit(playbook: str, credit: bool, engine_tp: "float | None") -> "float | None":
    """The take profit that applies to this position, for the Holding log line. None: it has no target.
    The live models run to their own target; only other debit spreads use the engine's."""
    if squeeze_live.is_squeeze_position(playbook):
        return 100.0 * squeeze_live.squeeze_preview.TARGET
    own = next((key for prefix, key in (("PULLBACK9", "TRADING_PULLBACK9_TAKE_PROFIT_PCT"),
                                        ("ORB_D", "TRADING_ORB_TAKE_PROFIT_PCT"))
                if playbook.startswith(prefix)), None)
    if own:
        return XR.opt_float(own, 0.0) or None
    if pdhl_live.is_pdhl_position(playbook) or credit:
        return None
    return engine_tp


def execution_risk_agent(state: TradingState, broker: MockBrokerClient = None) -> dict:
    if os.path.exists(KILL_SWITCH_PATH):
        logger.warning("KILL_SWITCH.txt present — halting all algorithmic execution.")
        return {"execution_status": "HALTED", "buy_more_count": state.get("buy_more_count", 0)}

    broker = broker or default_mock_broker()
    halt = bool(state.get("macro_halt"))
    position = broker.get_open_position()
    force_close = is_past_force_close()
    in_warmup = _is_within_opening_warmup()

    action = "HOLD"
    exit_reason = ""
    playbook = ""

    # ---- Managing the open position -------------------------------------
    # Exit order (section 261): force close -> engine take-profit -> QQQ back
    # at the 1-minute 20-SMA -> profit lock (section 271) -> stop with
    # confirmation -> hold. A row left by a retired window still gets the stop
    # and the force close.
    if position is not None:
        return_pct = position.return_pct
        _tp, stop_pct, _ro = thresholds_for(
            position.playbook, (TAKE_PROFIT_PCT, STOP_LOSS_PCT, STOP_LOSS_PCT))
        # Ticked every cycle, before the ladder, so recoveries reach the clock.
        orb_pos = orb_live.is_orb_position(getattr(position, "playbook", ""))
        pdhl_pos = pdhl_live.is_pdhl_position(getattr(position, "playbook", ""))
        solo_pos = orb_pos or pdhl_pos                  # no engine take profit / profit lock: these run to their own exit
        if orb_pos:
            stop_pct = orb_live.backstop_pct()          # a wide backstop only; the ORB stop is structural
        elif pdhl_pos:
            stop_pct = pdhl_live.backstop_pct()         # likewise: the PDHL stop is on the underlying
        if squeeze_live.is_squeeze_position(getattr(position, "playbook", "")):
            stop_pct = squeeze_live.stop_pct()          # its own, not the pullback model's setting
        stop_ok = _stop_confirmed(position, return_pct, stop_pct)
        touch_pos = (getattr(position, "playbook", "") or "").startswith("BAND_TOUCH")
        band = _band_touch() if ((touch_pos or solo_pos) and not force_close) else None
        engine_tp = PB.ENGINE_TAKE_PROFIT_PCT
        lock_floor = XR.opt_float("TRADING_ENGINE_PROFIT_LOCK_PCT", 20.0)
        lock_arm = XR.opt_float("TRADING_ENGINE_PROFIT_LOCK_ARM_PCT", 30.0)
        if lock_arm is None:
            lock_arm = engine_tp
        peak = max(position.peak_return_pct or 0.0, return_pct)

        if force_close:
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "FORCE_CLOSE"
        elif (squeeze_reason := squeeze_live.exit_reason(getattr(position, "playbook", ""), return_pct, peak)):
            logger.info("Squeeze exit [%s]: %s at %+.1f%% — booking.", squeeze_reason, position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", squeeze_reason
        elif pullback9.take_profit_hit(getattr(position, "playbook", ""), return_pct):
            logger.info("Pullback take-profit: %s at %+.1f%% — booking.", position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "TAKE_PROFIT"
        elif pullback9.ratchet_hit(getattr(position, "playbook", ""), peak, return_pct):
            logger.info("Pullback ratchet: %s peaked %+.1f%% and is back to %+.1f%% — booking.",
                        position.strategy, peak, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "RATCHET"
        elif pullback9.breakeven_hit(getattr(position, "playbook", ""), peak, return_pct):
            logger.info("Pullback breakeven: %s peaked %+.1f%% and is back to %+.1f%% — booking.",
                        position.strategy, peak, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "BREAKEVEN"
        elif orb_pos and (note_reason := orb_live.note_exit(
                getattr(position, "playbook", ""), return_pct, peak, datetime.now(ZoneInfo("America/New_York")))):
            logger.info("ORB exit [%s]: %s at %+.1f%% — booking.", note_reason, position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", note_reason
        elif orb_pos and band and _orb_exit(position, band, return_pct) is not None:
            exit_reason = _orb_exit(position, band, return_pct)
            logger.info("ORB exit [%s]: %s at %+.1f%% (QQQ %.2f, 9-EMA %s) — booking.", exit_reason,
                        position.strategy, return_pct, band["spot"],
                        "n/a" if band.get("ema9") is None else f"{band['ema9']:.2f}")
            broker.sell_all(position.underlying)
            action = "SELL_ALL"
        elif pdhl_pos and band and _pdhl_exit(position, band) is not None:
            exit_reason = _pdhl_exit(position, band)
            logger.info("PDHL exit [%s]: %s at %+.1f%% (QQQ %.2f) — booking.", exit_reason, position.strategy, return_pct, band["spot"])
            broker.sell_all(position.underlying)
            action = "SELL_ALL"
        elif (engine_tp is not None and not solo_pos and not is_credit(position.strategy)
              and return_pct >= engine_tp):
            logger.info("Engine take-profit: %s at %+.1f%% reached the %+.0f%% setting — booking.",
                        position.strategy, return_pct, engine_tp)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "TAKE_PROFIT"
        elif (touch_pos and _touch_target_hit(position, band)
              and return_pct >= BAND_TOUCH_MIN_PROFIT_PCT):
            logger.info("Band touch: QQQ %.2f is back at the SMA %.2f — booking %s at %+.1f%%.",
                        band["spot"], band["mid"], position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "TAKE_PROFIT"
        elif (EMA9_CUT_ON and touch_pos and band and band.get("ema9") is not None
              and not is_credit(position.strategy)
              and XR.ema9_cut(position.strategy == BULL_CALL_SPREAD, band["last_close"], band["ema9"],
                              return_pct, XR.opt_float("TRADING_ENGINE_EMA9_CUT_MIN_PCT", 0.0) or 0.0)):
            logger.info("EMA9 cut: the 1-minute close %.2f is beyond the 9-EMA %.2f against %s at %+.1f%% — booking.",
                        band["last_close"], band["ema9"], position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "EMA9_CUT"
        elif (not solo_pos and not is_credit(position.strategy)
              and XR.profit_lock(peak, return_pct, lock_arm, lock_floor)):
            logger.info("Engine profit lock: %s peaked %+.1f%% (lock arms at %+.0f%%) and is back "
                        "to %+.1f%% (lock %+.0f%%) — booking what is left.",
                        position.strategy, peak, lock_arm, return_pct, lock_floor)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "PROFIT_LOCK"
        elif return_pct <= stop_pct and stop_ok:
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "STOP_LOSS"
        elif band_time_up(position, datetime.now(timezone.utc)):
            logger.info("Band touch: held %d min — closing %s at %+.1f%%.",
                        BAND_TOUCH_MAX_HOLD_MINUTES, position.strategy, return_pct)
            broker.sell_all(position.underlying)
            action, exit_reason = "SELL_ALL", "TIME_LIMIT"
        else:
            target = shown_take_profit(getattr(position, "playbook", "") or "", is_credit(position.strategy), engine_tp)
            logger.info("Holding %s at %+.1f%% (stop %+.0f%%%s)%s.",
                        position.strategy, return_pct, stop_pct,
                        f", take-profit {target:+.0f}%" if target is not None else "",
                        f", QQQ {band['spot']:.2f} vs SMA {band['mid']:.2f}" if band else "")

    # ---- Entry: live ORB (off by default), then the 1-minute band touch ----
    # Side by side (service.execute_and_persist_cycle) each slot enters only its own models.
    slot = getattr(broker, "slot", None)                # None: one position for every model
    no_entry = getattr(broker, "no_entry", False)
    if position is None and not force_close and not no_entry and slot == "squeeze":
        _sq = _squeeze_entry(broker, datetime.now(ZoneInfo("America/New_York")), in_warmup, halt)
        if _sq is not None:
            action, playbook = _sq
    elif position is None and not force_close and not no_entry and slot != "band":
        _orb = _orb_entry(broker, datetime.now(ZoneInfo("America/New_York")), in_warmup, halt)
        if _orb is not None:
            action, playbook = _orb
        else:
            _pd = _pdhl_entry(broker, datetime.now(ZoneInfo("America/New_York")), in_warmup, halt)
            if _pd is not None:
                action, playbook = _pd
            elif slot is None:                          # second live model: only when nothing else entered
                _sq = _squeeze_entry(broker, datetime.now(ZoneInfo("America/New_York")), in_warmup, halt)
                if _sq is not None:
                    action, playbook = _sq

    # ---- Entry: the 1-minute band touch ----------------------------------
    # Checked after management, so a cycle that books the target can re-enter
    # on the next touch without sitting out a minute. Never straight after a
    # stop: the loss cooldown decides that.
    may_reenter = position is None or exit_reason in ("TAKE_PROFIT", "PROFIT_LOCK")
    entry_window = window_for()
    if (broker.get_open_position() is None and may_reenter and not in_warmup
            and slot != "squeeze" and not no_entry and not force_close
            and not (slot == "main" and BAND_TOUCH_SLOPE_MODE)        # side by side it has a slot of its own
            and entry_window is not None):
        tier, bullish = None, False
        tb = _band_touch()
        if tb:
            tb["touch"] = entry_touch(tb)
            from .quote_recorder import record as _record_quotes
            _record_quotes(tb)
        if tb and tb["touch"] and not halt and not state.get("breadth_unavailable"):
            _bull = tb["touch"] == "LOWER"
            if win_pause_active() or entry_cap_reached() or midday_pause_active():
                pass
            elif blocked_direction() == ("bullish" if _bull else "bearish"):
                pass
            elif BAND_TOUCH_SLOPE_MODE:
                why = slope_refusal(_bull, state, datetime.now(NY))
                if why:
                    logger.info("Band touch: %s", why)
                else:
                    tier, bullish = "TOUCH", _bull
            elif put_cutoff_refusal(_bull):
                logger.info("Band touch: %s", put_cutoff_refusal(_bull))
            elif put_trend_refusal(_bull, tb):
                logger.info("Band touch: %s", put_trend_refusal(_bull, tb))
            elif call_open_refusal(_bull, tb):
                logger.info("Band touch: %s", call_open_refusal(_bull, tb))
            elif extreme_refusal(_bull, tb, state):
                logger.info("Band touch: %s", extreme_refusal(_bull, tb, state))
            elif macro_refusal(_bull, state):
                logger.info("Band touch: %s", macro_refusal(_bull, state))
            elif trend_refusal(_bull, tb):
                logger.info("Band touch: %s", trend_refusal(_bull, tb))
            elif not call_trend_ok(_bull, tb) and addq_refusal(_bull, state):
                logger.info("Band touch: %s", addq_refusal(_bull, state))
            elif macd_refusal(_bull, tb):
                logger.info("Band touch: %s", macd_refusal(_bull, tb))
            else:
                tier, bullish = "TOUCH", _bull
        if tb:
            _sig = "CALL" if tb["touch"] == "LOWER" else "PUT"      # LOWER/UPPER is the internal side code
            _rule = f"SMA{BAND_TOUCH_SLOPE_PERIOD} slope" if BAND_TOUCH_SLOPE_MODE else "EMA9/SMA20"
            if tier:
                verdict = f"{_rule} {_sig} signal -> {'call' if bullish else 'put'} spread"
            elif tb["touch"]:
                verdict = f"{_rule} {_sig} signal refused" + (" (macro halt)" if halt else "")
            else:
                verdict = "no signal"
            _r = addq_ratio(state)
            logger.info("Band touch read: QQQ %.2f, %d-SMA %.2f (band %.2f / %.2f) — %s.%s",
                        tb["spot"], BAND_TOUCH_SLOPE_PERIOD if BAND_TOUCH_SLOPE_MODE else BAND_TOUCH_PERIOD, tb["mid"], tb["lower"], tb["upper"], verdict,
                        "" if _r is None else f" ADDQ {_r:+.2f}.")

        if tier is not None:
            window = window_for_direction(bullish)
            eq = current_equity(POSITION_BUDGET)
            # THE QQQ 0DTE BUCKET SWITCH (section 227). Off means no NEW engine
            # entries; an open position is still managed. Read per cycle.
            bucket_on = os.getenv("TRADING_BUCKET_QQQ_0DTE", "false").lower() == "true"
            streak = 0
            if not bucket_on:
                window = None
                action = "BUCKET_OFF"
                logger.info("QQQ 0DTE bucket is OFF (TRADING_BUCKET_QQQ_0DTE) — no new entry.")
            elif eq.halted:
                window = None
                action = "HALTED_DAILY_LOSS"
            else:
                streak = consecutive_losses_today()
                if streak >= MAX_CONSECUTIVE_LOSSES:
                    logger.warning(
                        "%d consecutive losing trades today — standing down for the session.", streak,
                    )
                    window = None
                    action = "HALTED_LOSS_STREAK"

            if window is not None:
                spot = float(tb["spot"])
                atm_strike = round_to_strike(spot)
                try:
                    chain = fetch_option_chain()
                except Exception:
                    logger.exception("Chain fetch failed — pricing from the model.")
                    chain = {}
                strategy = BULL_CALL_SPREAD if bullish else BEAR_PUT_SPREAD
                long_strike, short_strike = strikes_for(window, atm_strike, bullish,
                                                        datetime.now(ZoneInfo("America/New_York")))
                # Buying a vertical fills at its natural ask; the model is the
                # fallback when the chain cannot price it.
                model_mid = estimate_spread_value(strategy, long_strike, short_strike, spot)
                net_debit = fill_price(model_mid, "buy")
                market = chain_vertical(chain, option_type_for(strategy),
                                        long_strike, short_strike) if chain else None
                if market is not None and market["ask"] > 0:
                    net_debit = market["ask"]
                quantity = broker.estimate_spread_quantity(eq.equity * ENTRY_FRACTION, net_debit)

                # Size to what the broker will actually be given once orders are
                # live, so the position, its P&L and the daily cap describe
                # what was sent.
                if tradier_orders.LIVE_ORDERS and quantity > tradier_orders.MAX_CONTRACTS:
                    logger.info("Sizing %d contracts down to the %d live-order cap.",
                                quantity, tradier_orders.MAX_CONTRACTS)
                    quantity = tradier_orders.MAX_CONTRACTS

                # Half size after a loss.
                if streak > 0 and quantity > 1:
                    logger.info("Re-entry after %d loss(es) today — halving size from %d to %d contracts.",
                                streak, quantity, quantity // 2)
                    quantity = quantity // 2

                # Risk allocation: how much of the day's loss budget this trade
                # may consume at its stop.
                risk_share = REENTRY_RISK_SHARE if streak > 0 else DEFAULT_RISK_SHARE
                stop_pct_for_entry = thresholds_for(
                    window.name, (TAKE_PROFIT_PCT, STOP_LOSS_PCT, STOP_LOSS_PCT))[1]
                risk_per_contract = abs(stop_pct_for_entry) / 100.0 * net_debit * 100
                risk_budget = risk_share * eq.daily_loss_limit
                if risk_per_contract > 0:
                    max_by_risk = int(risk_budget // risk_per_contract)
                    if max_by_risk < quantity:
                        logger.info(
                            "Risk allocation: %.0f%% of the $%.0f daily budget ($%.0f); one contract "
                            "stops at $%.0f — sizing %d contracts, not %d.",
                            risk_share * 100, eq.daily_loss_limit, risk_budget,
                            risk_per_contract, max_by_risk, quantity)
                        quantity = max_by_risk

                # The tail cap: the premium paid is what a debit spread loses
                # when the stop does not get a chance to work.
                structural_per_contract = net_debit * 100
                if quantity > 0 and structural_per_contract > 0:
                    max_by_tail = int((MAX_POSITION_RISK_PCT * eq.equity) // structural_per_contract)
                    if max_by_tail < quantity:
                        logger.info(
                            "Tail cap: %d contracts would put $%.0f at risk, above %.0f%% of $%.0f "
                            "equity — sizing %d.", quantity, quantity * structural_per_contract,
                            MAX_POSITION_RISK_PCT * 100, eq.equity, max_by_tail)
                        quantity = max_by_tail

                # SECTION 249: AT LEAST ONE CONTRACT, when the budget covers it.
                if (quantity <= 0 and MIN_ONE_CONTRACT and structural_per_contract > 0
                        and structural_per_contract <= POSITION_BUDGET):
                    logger.info(
                        "Sizing: the fractional caps round to 0, but one contract ($%.0f at "
                        "risk) fits the $%.0f budget — sizing 1 (TRADING_MIN_ONE_CONTRACT).",
                        structural_per_contract, POSITION_BUDGET)
                    quantity = 1
                if BAND_TOUCH_SLOPE_MODE:       # its own size, not the engine's order cap
                    quantity = BAND_TOUCH_SLOPE_CONTRACTS if quantity > 0 else 0
                # SIZE AGAINST THE MONEY IN THE ACCOUNT (section 239).
                quantity = cap_to_buying_power(quantity, structural_per_contract)
                if quantity <= 0:
                    logger.info(
                        "Sizing: %s sized to 0 contracts at $%.2f — entry %.0f%% of $%.0f equity; "
                        "risk $%.2f of the $%.2f daily limit vs $%.0f at the stop; tail cap $%.0f "
                        "vs $%.0f per contract. No entry.%s",
                        window.name, net_debit, ENTRY_FRACTION * 100, eq.equity, risk_budget,
                        eq.daily_loss_limit, risk_per_contract, MAX_POSITION_RISK_PCT * eq.equity,
                        structural_per_contract,
                        "" if MIN_ONE_CONTRACT else
                        " (TRADING_MIN_ONE_CONTRACT would size 1 if one fits the budget.)")

                if quantity > 0:
                    try:
                        log_price_divergence(option_type_for(strategy), long_strike, short_strike,
                                             model_mid, f"entry {window.name}")
                    except Exception:
                        logger.exception("Chain divergence log failed — entering anyway.")
                    playbook = f"{window.name}:{tier}"
                    tp_note = (f", take-profit {PB.ENGINE_TAKE_PROFIT_PCT:+.0f}%"
                               if PB.ENGINE_TAKE_PROFIT_PCT is not None else "")
                    logger.info(
                        "Entering %s via %s: %d contracts, long %.1f / short %.1f at $%.2f "
                        "(equity $%.2f, exit at the 20-SMA, stop %+.0f%%%s)",
                        "BULL" if bullish else "BEAR", playbook, quantity, long_strike,
                        short_strike, net_debit, eq.equity, stop_pct_for_entry, tp_note)
                    if bullish:
                        broker.place_bull_call_spread("QQQ", quantity, long_strike, short_strike,
                                                      net_debit, playbook)
                        action = "BUY_CALL_SPREAD"
                    else:
                        broker.place_bear_put_spread("QQQ", quantity, long_strike, short_strike,
                                                     net_debit, playbook)
                        action = "BUY_PUT_SPREAD"

    return {
        "execution_status": action,
        "exit_reason": exit_reason,
        "playbook": playbook,
        "buy_more_count": state.get("buy_more_count", 0),
    }
