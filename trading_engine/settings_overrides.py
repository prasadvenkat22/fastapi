"""Operator-tunable trading settings, changed without touching .env.production.

WHY A SECOND FILE. Every knob in this engine is an environment variable read
once at import (orphans.py, nodes.py, scripts/dte0_trade.py). Changing one used
to mean editing .env.production on the droplet and recreating the `app`
container -- a minute of missed cron cycles, and a hand edit of a file that
also holds the database password and API keys.

cron starts a FRESH Python process every minute (scripts/install_cron.sh), and
every one of those imports this package before it reads a single knob. So a
small file of overrides, loaded into os.environ from trading_engine/__init__,
is picked up by the next cycle with no restart. The `app` bind-mounts the repo
at /app, so the file the API writes is the file cron reads.

PRECEDENCE: trading_overrides.env  >  .env.production  >  the code default.
Delete a line (or `settings.py unset KEY`) and the .env.production value is
back in force on the next cycle.

WHITELIST ONLY. Only keys in REGISTRY can be written, each validated against
its type and bounds. The file is loaded into the environment of processes
that hold broker credentials; it must never become a way to set arbitrary
variables (TRADIER_*, DATABASE_URL, ...). read_file() enforces the same whitelist,
so a hand-edited line for any other key is ignored and reported.

WHAT DOES NOT PICK IT UP LIVE: the uvicorn process read its constants at
startup, so the rule columns on /trading/positions show the values from the
last `app` recreate. The trading decisions themselves are cron's, and cron
sees the change on its next minute.

The on/off switches that decide whether the engine trades at all
(TRADING_DTE0_LIVE, TRADING_MANAGE_ORPHANS) are deliberately NOT tunable here.
The kill switch is the runtime off; going live stays a .env.production edit.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Literal, Optional

Kind = Literal["float", "int", "bool", "time"]

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OVERRIDES_PATH = os.getenv("TRADING_OVERRIDES_PATH",
                           os.path.join(_REPO_ROOT, "trading_overrides.env"))
AUDIT_PATH = os.getenv("TRADING_OVERRIDES_AUDIT",
                       os.path.join(_REPO_ROOT, "trading_overrides.log"))

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    group: str
    kind: Kind
    default: str               # the code default when neither file sets it
    help: str
    unit: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    allow_blank: bool = False  # "" is valid: "disabled" on a time, "follow the other knob" on a number
    # SECTION 261: the settings page's book cards. book is qqq / s0 / w3 / w7 /
    # global; order sorts the card (multiples of 10 are the core rows every
    # book card shares, in the same order; 41-49 are the QQQ band details).
    # 0 = an Advanced row.
    book: str = ""
    order: int = 0


G_ENGINE = "QQQ engine exits (the engine's own trades)"
G_0DTE = "0DTE exits"
G_WEEKLY = "Weekly shared defaults (3-day and 7-day)"
G_W3 = "3-day spreads (bought 2-4 days before expiry)"
G_W7 = "7-day spreads (bought 5+ days before expiry)"
G_ACCOUNT = "Account"
G_ENTRY = "Entries & budgets"
G_BUCKETS = "Trade buckets (new entries on/off)"
G_STRUCT = "Entry structure gates (all buckets)"
G_PICK0 = "0DTE stocks: strike selection"

REGISTRY: tuple[Setting, ...] = (
    # --- Buckets: new entries only; open positions are always managed --------
    # OFF BY DEFAULT (operator, 2026-09-24): nothing opens a new trade until a
    # bucket is switched on in /desk/settings (or `tset set ...=true`).
    Setting("TRADING_BUCKET_QQQ_0DTE", "QQQ 0DTE (engine)", G_BUCKETS, "bool", "false",
            "The BAND TOUCH model's on/off switch (the engine's own QQQ same-day entries). Off: no new entries; an open "
            "position is still managed. Its rules and record are on the 'SMA slope turn entries' row."),
    Setting("TRADING_POSITION_BUDGET", "QQQ 0DTE budget", G_BUCKETS, "float", "230",
            "Capital the engine sizes a QQQ same-day entry against (realised equity, daily-loss "
            "limit and position risk are all scaled from it).", "$", 0, 1_000_000),
    Setting("TRADING_MIN_ONE_CONTRACT", "QQQ engine: at least 1 contract", G_BUCKETS, "bool", "false",
            "The engine's caps are fractions of its budget (entry 20%, tail 15%, a 6% daily-loss limit), so on a "
            "small budget they round every entry to 0. On: buy 1 contract when one fits the budget and buying "
            "power. One stop-out can exceed the daily-loss limit and halt the day."),
    Setting("TRADING_MAX_ENTRIES_QQQ_0DTE", "QQQ 0DTE: entries per day", G_BUCKETS, "int", "0",
            "Most entries the engine makes in one session. 0 = no cap.", "", 0, 50),
    Setting("TRADING_BAND_TOUCH_START", "Entries start (ET)", G_BUCKETS, "time", "09:40", "First entry time (ET)."),
    Setting("TRADING_BAND_TOUCH_END", "Entries end (ET)", G_BUCKETS, "time", "15:00", "Last entry time (ET). Entries after 14:00 are allowed only here."),
    Setting("TRADING_BAND_TOUCH_WIDTH", "Band touch: spread width (morning)", G_BUCKETS, "float", "2",
            "Strike width of the in-the-money debit spread, before the afternoon time below.", "$", 1, 10),
    Setting("TRADING_BAND_TOUCH_WIDTH_PM", "Band touch: spread width (afternoon)", G_BUCKETS, "float", "2",
            "Strike width from the afternoon time on. Same as the morning width = one width all day.", "$", 1, 10),
    Setting("TRADING_BAND_TOUCH_PM_FROM", "Band touch: afternoon from", G_BUCKETS, "time", "13:00",
            "Entries at or after this time (ET) use the afternoon width."),
    Setting("TRADING_VIX_LEVEL_MAX", "Macro halt: VIX ceiling", G_BUCKETS, "float", "22",
            "No entries, calls or puts, while VIX is at or above this level. Replay: days with a VIX close "
            "of 18-22 lost money (28% wins). 0 = no ceiling.", "", 0, 80),
    Setting("TRADING_BAND_TOUCH_SD", "Band touch: band width (SD)", G_BUCKETS, "float", "2.5",
            "Standard deviations from the 20-SMA.", "sd", 1, 4),
    Setting("TRADING_BAND_TOUCH_PERIOD", "Band touch: SMA period", G_BUCKETS, "int", "20",
            "Number of 1-minute bars in the moving average.", "bars", 5, 100),
    Setting("TRADING_BAND_TOUCH_SD_HI", "Fast-day band width (SD)", G_BUCKETS, "float", "3",
            "On a fast day (the recent range below) the band widens to this many standard "
            "deviations so a mid-move print is not a touch. 0 = off, always use the band width.",
            "sd", 0, 5),
    Setting("TRADING_BAND_TOUCH_VOL_PCT", "Fast-day band: range trigger", G_BUCKETS, "float", "0.35",
            "A day is 'fast' when the last 30 one-minute closes span more than this percent of "
            "price. Replay: 0.30-0.40 held the edge and cut the worst day.", "%", 0, 3),
    Setting("TRADING_BAND_TOUCH_VOL_BARS", "Fast-day band: range window", G_BUCKETS, "int", "30",
            "Number of 1-minute bars the range is measured over.", "bars", 5, 120),
    Setting("TRADING_BUCKET_STOCK_0DTE", "Single-stock 0DTE (rotation)", G_BUCKETS, "bool", "false",
            "dte0_trade.py same-day entries on single names. Off: screens and logs only."),
    Setting("TRADING_DTE0_MAX_BUDGET", "Single-stock 0DTE budget", G_BUCKETS, "float", "1500",
            "Total the same-day rotation commits per run, split across its max trades.",
            "$", 0, 1_000_000),
    Setting("TRADING_DTE0_QQQ_GATE", "Single-stock 0DTE: use the QQQ entry rules", G_BUCKETS, "bool", "true",
            "Same-day single-stock spreads must also pass the QQQ engine's entry logic on that stock: EMA9/SMA20 regime, "
            "ADDQ minimum and direction, no chasing the day's extreme, no new puts after the put cutoff. "
            "Uses the Band touch settings above."),
    Setting("TRADING_MAX_TRADES_STOCK_0DTE", "Trades per run", G_BUCKETS, "int", "",
            "Most new spreads one 5-minute run may open. Blank = the cron's --max-trades (4).",
            "", 1, 20, allow_blank=True),
    Setting("TRADING_MAX_TRADES_STOCK_W3", "Trades per run", G_BUCKETS, "int", "",
            "Most new spreads one 3-day run (09:50 / 13:50) may open. Blank = the cron's --max-trades (3).",
            "", 1, 20, allow_blank=True),
    Setting("TRADING_MAX_TRADES_STOCK_W7", "Trades per run", G_BUCKETS, "int", "",
            "Most new spreads one 7-day run (09:50 / 13:50) may open. Blank = the cron's --max-trades (3).",
            "", 1, 20, allow_blank=True),
    Setting("TRADING_MAX_ENTRIES_STOCK_0DTE", "Single-stock 0DTE: entries per day", G_BUCKETS, "int", "0",
            "Most new spreads this bucket opens in one session (manual spreads on its names count). "
            "0 = no cap; --max-trades still limits each run.", "", 0, 50),
    # Section 245: the weekly book is two buckets. A run's type is the expiry it
    # buys (5+ days out = 7-day); a position keeps the type it was bought as.
    Setting("TRADING_BUCKET_STOCK_W3", "Single-stock 3-day (rotation)", G_BUCKETS, "bool", "false",
            "Weekly-book runs buying an expiry 2-4 days out (the Mon-Wed schedule). Off: screens and logs only."),
    Setting("TRADING_W3_MAX_BUDGET", "Single-stock 3-day budget", G_BUCKETS, "float", "",
            "Cap on the 3-day bucket (minus its open spreads, never above buying power). "
            "Blank = the old shared weekly budget.", "$", 0, 1_000_000, allow_blank=True),
    Setting("TRADING_MAX_ENTRIES_STOCK_W3", "Single-stock 3-day: entries per day", G_BUCKETS, "int", "0",
            "Most new spreads this bucket opens in one session (manual spreads on its names count). "
            "0 = no cap; --max-trades still limits each run.", "", 0, 50),
    Setting("TRADING_BUCKET_STOCK_W7", "Single-stock 7-day (rotation)", G_BUCKETS, "bool", "false",
            "Weekly-book runs buying an expiry 5+ days out (the Thu-Fri schedule). Off: screens and logs only."),
    Setting("TRADING_W7_MAX_BUDGET", "Single-stock 7-day budget", G_BUCKETS, "float", "",
            "Cap on the 7-day bucket (minus its open spreads, never above buying power). "
            "Blank = the old shared weekly budget.", "$", 0, 1_000_000, allow_blank=True),
    Setting("TRADING_MAX_ENTRIES_STOCK_W7", "Single-stock 7-day: entries per day", G_BUCKETS, "int", "0",
            "Most new spreads this bucket opens in one session (manual spreads on its names count). "
            "0 = no cap; --max-trades still limits each run.", "", 0, 50),
    # --- Section 241: where in the range / which side of the midline -------
    Setting("TRADING_WEEKRANGE_GUARD", "Week-range guard", G_STRUCT, "bool", "false",
            "Single-stock books: no call spread (bullish) near the week's high, no put spread "
            "(bearish) near its low. Range = last 5 sessions. Measured: at the top 10% the next "
            "4 days were up 34% of the time vs 53% mid-range."),
    Setting("TRADING_WEEKRANGE_CALL_MAX", "No calls above (share of week range)", G_STRUCT, "float", "0.90",
            "Bullish entries refused at or above this position in the week's range.", "x range", 0.5, 1),
    Setting("TRADING_WEEKRANGE_PUT_MIN", "No puts below (share of week range)", G_STRUCT, "float", "0.10",
            "Bearish entries refused at or below this position in the week's range.", "x range", 0, 0.5),
    Setting("TRADING_PULLBACK_GATE_WEEKLY", "Weekly: wait for the hourly pullback", G_STRUCT, "bool", "false",
            "Weekly book: a call needs the last hourly close BELOW its 20-SMA, a put ABOVE it. "
            "Measured: below the midline, up 4 days later 60% vs 42%."),
    Setting("TRADING_PULLBACK_GATE_0DTE", "0DTE stocks: wait for the 5-min pullback", G_STRUCT, "bool", "false",
            "Single-stock 0DTE: a call needs price BELOW the 5-min 20-SMA, a put ABOVE it. Measured "
            "weak (47% vs 43% up by the close)."),
    Setting("TRADING_MACRO_BAD_PUTS_ONLY", "Macro BAD: put spreads only (stocks)", G_STRUCT, "bool", "false",
            "Single-stock books refuse bullish spreads while the engine's macro verdict is BAD. NOT "
            "supported by the measurement (macro gates showed no direction)."),
    # Section 261: the band picks the side for each stock book.
    Setting("TRADING_BOLLINGER_GATE_DTE0", "Single-stock 0DTE: Bollinger band", G_STRUCT, "bool", "false",
            "On: only trade a name outside its 5-minute 20-period 2-SD band -- at/below the lower band "
            "call spreads only, at/above the upper band put spreads only, inside the band no trade."),
    Setting("TRADING_BOLLINGER_GATE_W3", "3-day: Bollinger band", G_STRUCT, "bool", "false",
            "On: only trade a name outside its HOURLY 20-period 2-SD band -- at/below the lower band "
            "call spreads only, at/above the upper band put spreads only, inside the band no trade."),
    Setting("TRADING_BOLLINGER_GATE_W7", "7-day: Bollinger band", G_STRUCT, "bool", "false",
            "On: only trade a name outside its HOURLY 20-period 2-SD band -- at/below the lower band "
            "call spreads only, at/above the upper band put spreads only, inside the band no trade."),
    Setting("TRADING_TREND_CHECK_DTE0", "Single-stock 0DTE: trend check", G_STRUCT, "bool", "false",
            "On: no put spread while the 5-minute 20-SMA is rising, no call spread while it is falling "
            "(rise/fall = more than the trend size below over the trend window). Stops fading a "
            "name that keeps riding its band."),
    Setting("TRADING_TREND_BARS_DTE0", "Single-stock 0DTE: trend window", G_STRUCT, "int", "15",
            "Number of 5-minute bars over which the 20-SMA's change is measured.", "bars", 3, 60),
    Setting("TRADING_TREND_MIN_PCT_DTE0", "Single-stock 0DTE: trend size", G_STRUCT, "float", "0.15",
            "How far the 20-SMA must move over the window, as a percent of the stock's price, to "
            "count as a trend.", "%", 0, 10),
    Setting("TRADING_TREND_CHECK_W3", "3-day: trend check", G_STRUCT, "bool", "false",
            "On: no put spread while the hourly 20-SMA is rising, no call spread while it is falling "
            "(rise/fall = more than the trend size below over the trend window). Stops fading a "
            "name that keeps riding its band."),
    Setting("TRADING_TREND_BARS_W3", "3-day: trend window", G_STRUCT, "int", "6",
            "Number of hourly bars over which the 20-SMA's change is measured.", "bars", 3, 60),
    Setting("TRADING_TREND_MIN_PCT_W3", "3-day: trend size", G_STRUCT, "float", "0.5",
            "How far the 20-SMA must move over the window, as a percent of the stock's price, to "
            "count as a trend.", "%", 0, 10),
    Setting("TRADING_TREND_CHECK_W7", "7-day: trend check", G_STRUCT, "bool", "false",
            "On: no put spread while the hourly 20-SMA is rising, no call spread while it is falling "
            "(rise/fall = more than the trend size below over the trend window). Stops fading a "
            "name that keeps riding its band."),
    Setting("TRADING_TREND_BARS_W7", "7-day: trend window", G_STRUCT, "int", "6",
            "Number of hourly bars over which the 20-SMA's change is measured.", "bars", 3, 60),
    Setting("TRADING_TREND_MIN_PCT_W7", "7-day: trend size", G_STRUCT, "float", "0.5",
            "How far the 20-SMA must move over the window, as a percent of the stock's price, to "
            "count as a trend.", "%", 0, 10),
    # --- The engine's own QQQ trades (trading_engine/nodes.py) ---------------
    # Section 228. The 0DTE group below is orphans.py, which manages positions the
    # engine did NOT open; the QQQ bucket's trades exit on these instead.
    # Stop and profit first (operator, 2026-10-04).
    Setting("TRADING_ENGINE_STOP_PCT", "QQQ engine stop loss", G_ENGINE, "float", "-35",
            "Sell the engine's QQQ spread when its return on cost falls to this.", "%", -100, 0),
    Setting("TRADING_STOP_CONFIRM_MINUTES", "QQQ engine stop confirmation", G_ENGINE, "float", "1",
            "Minutes the engine's stop level must hold before it sells. 0 = the first reading "
            "past the stop.", "min", 0, 30),
    Setting("TRADING_BAND_TOUCH_MACRO_GATE", "Macro gate", G_ENGINE, "bool", "false",
            "On: a call needs the 10-year yield not up more than the yield limit since the open, crude "
            "not up more than the oil limit, and the QQQ macro news not bearish; a put needs the mirror "
            "(not falling that much, news not bullish)."),
    Setting("TRADING_BAND_TOUCH_MACRO_YIELD_BPS", "Macro gate: yield limit", G_ENGINE, "float", "2",
            "Basis points the 10-year may move against the trade since the open.", "bp", 0, 50),
    Setting("TRADING_BAND_TOUCH_MACRO_OIL_PCT", "Macro gate: oil limit", G_ENGINE, "float", "0.5",
            "Percent crude may move against the trade since the open.", "%", 0, 10),
    Setting("TRADING_BAND_TOUCH_MACD_CHECK", "MACD check", G_ENGINE, "bool", "false",
            "On: a call needs the 1-minute MACD histogram rising (the drop is losing speed), a put "
            "needs it falling."),
    Setting("TRADING_BAND_TOUCH_TREND_CHECK", "Trend check", G_ENGINE, "bool", "false",
            "On: no put spread while the 1-minute 20-SMA is rising, no call spread while it is "
            "falling (rise/fall = more than the trend size below over the trend window). Stops "
            "fading a market that keeps riding the band."),
    Setting("TRADING_BAND_TOUCH_TREND_BARS", "Trend check: window", G_ENGINE, "int", "30",
            "Minutes over which the 20-SMA's change is measured.", "min", 3, 120),
    Setting("TRADING_BAND_TOUCH_TREND_MIN", "Trend check: size", G_ENGINE, "float", "0.25",
            "How many dollars the 20-SMA must move over the window to count as a trend.",
            "$", 0, 10),
    Setting("TRADING_BAND_TOUCH_SLOPE_MODE", "SMA slope turn entries", G_ENGINE, "bool", "false",
            "BAND TOUCH MODEL. BET: a stretched price snaps back. CHART: 1-minute, 9:40 to 15:30 ET. VARIABLES: Bollinger "
            "band (10 SMA, 2 SD), the 10 SMA turning within 5 minutes of the touch, the 9 EMA turning the same way, and "
            "market breadth (ADDQ) moving that way over 15 minutes. Call after the lower band, put after the upper. TRADE: "
            "2 contracts from 2027-01-04, at-the-money $3 spread; two trades, a 3rd and 4th only after wins. EXIT: +40%, back "
            "to the 10 SMA with 20% or more, +20% after reaching +30%, -35% confirmed 1 minute, 40 minutes, or 15:35. "
            "REPLAY (60 sessions to 2026-12-29, real option prices, 2c slippage): 168 trades, 64% won, EV +$3.80 a trade, "
            "+$635. The rule was picked on these same days, so expect less. Break-even win rate about 58%. Off: the older "
            "EMA9 entries replace it. Needs ADDQ direction minutes above 0 (15)."),
    Setting("TRADING_BAND_TOUCH_SLOPE_SD", "SMA slope turn: band width", G_ENGINE, "float", "2",
            "Standard deviations price must reach before the turn counts.", "SD", 0.5, 5),
    Setting("TRADING_BAND_TOUCH_SLOPE_WAIT", "SMA slope turn: wait", G_ENGINE, "int", "5",
            "Minutes after the band touch within which the SMA must turn.", "min", 1, 120),
    Setting("TRADING_BAND_TOUCH_SLOPE_PERIOD", "SMA slope turn: SMA period", G_ENGINE, "int", "10",
            "Length of the average that must turn, also the band's middle and the SMA exit.", "bars", 3, 100),
    Setting("TRADING_BAND_TOUCH_SLOPE_MAX_TRADES", "SMA slope turn: trades per day", G_ENGINE, "int", "4",
            "Two trades, then one more only while the latest one won, up to this many. 0 = no upper limit.",
            "", 0, 20),
    Setting("TRADING_BAND_TOUCH_SLOPE_CONTRACTS", "SMA slope turn: contracts", G_ENGINE, "int", "1",
            "Contracts per trade.", "", 1, 10),
    Setting("TRADING_BAND_TOUCH_MAX_HOLD_MINUTES", "Band touch: time limit", G_ENGINE, "int", "40",
            "Close a band touch that is still open after this many minutes. 0 = off.", "min", 0, 390),
    Setting("TRADING_BAND_TOUCH_EMA_MODE", "EMA9 slope entries", G_ENGINE, "bool", "true",
            "On: enter on the 1-minute 9-EMA slope instead of band touches. Call spread when the "
            "EMA9 was falling and has flattened or turned up; put spread when it was rising and "
            "has stalled or turned down. Exits are unchanged."),
    Setting("TRADING_BAND_TOUCH_EMA_BARS", "EMA9 slope: window", G_ENGINE, "int", "5",
            "Minutes over which the EMA9's change is measured.", "min", 2, 30),
    Setting("TRADING_BAND_TOUCH_EMA_MIN", "EMA9 slope: flat zone", G_ENGINE, "float", "0",
            "Dollars either side of zero that count as flat.", "$", 0, 1),
    Setting("TRADING_BAND_TOUCH_EMA_REGIME", "EMA9/SMA20 regime", G_ENGINE, "int", "2",
            "0 = off. 1 = EMA9 turn AND regime (EMA9 beyond the 20-SMA on the trade side, both "
            "sloping the same way, gap widening). 2 = regime alone (can fire every minute). Needs "
            "EMA9 slope entries on.", "", 0, 2),
    Setting("TRADING_BAND_TOUCH_EMA_GAP", "EMA9/SMA20 regime: minimum gap", G_ENGINE, "float", "0",
            "Dollars the EMA9 must sit beyond the 20-SMA.", "$", 0, 2),
    Setting("TRADING_BAND_TOUCH_SMA_SLOPE_BARS", "EMA9/SMA20 regime: 20-SMA window", G_ENGINE, "int", "3",
            "Minutes over which the 20-SMA must be rising (call) or falling (put). 0 = the EMA9 window.",
            "min", 0, 30),
    Setting("TRADING_BAND_TOUCH_ADDQ_SLOPE_MINUTES", "Band touch: ADDQ direction minutes", G_ENGINE, "float", "0",
            "0 = off. A call needs ADDQ rising and a put needs ADDQ falling over this many minutes."),
    Setting("TRADING_BAND_TOUCH_ADDQ_ENTRY_MIN", "Band touch: ADDQ needed to enter", G_ENGINE, "float", "0.2",
            "0 = off. A call needs ADDQ (net ratio, -1..+1) at or above +this, a put at or below -this."),
    Setting("TRADING_BAND_TOUCH_ADDQ_SLOPE_MIN", "Band touch: ADDQ direction min move", G_ENGINE, "float", "0.01",
            "Smallest net-ratio change (-1..+1) that counts as rising or falling."),
    Setting("TRADING_BAND_TOUCH_VWAP_UNTIL", "Band touch: VWAP gate until (ET)", G_ENGINE, "time", "12:00",
            "Calls only: the VWAP slope gate applies up to this time, then calls ignore VWAP. Puts always keep it. 16:00 = all day."),
    Setting("TRADING_MIDDAY_PAUSE_FROM", "Midday pause from (ET)", G_ENGINE, "time", "12:30",
            "Blank = off. From this time to the TO time, no new entry while today's realized P&L is negative. A winning day is never paused."),
    Setting("TRADING_MIDDAY_PAUSE_TO", "Midday pause to (ET)", G_ENGINE, "time", "13:30", "End of the midday pause window."),
    Setting("TRADING_BAND_TOUCH_PUT_END", "Band touch: last new put spread (ET)", G_ENGINE, "time", "14:00",
            "No new put spreads after this time (late-day gamma). Calls are unaffected. 16:00 = no cutoff."),
    Setting("TRADING_BAND_TOUCH_PUT_TREND_MINUTES", "Band touch: put needs QQQ down over (min)", G_ENGINE, "int", "30",
            "0 = off. A put needs QQQ below its price this many minutes ago (QQQ's own downtrend). Calls unaffected.",
            "min", 0, 240),
    Setting("TRADING_BAND_TOUCH_PUT_BELOW_SMA", "Band touch: put needs QQQ below its 20-SMA", G_ENGINE, "bool", "true",
            "A put also needs QQQ under its 1-minute 20-SMA. Calls unaffected."),
    Setting("TRADING_BAND_TOUCH_PUT_BELOW_OPEN", "Band touch: no put while QQQ is above the session open", G_ENGINE, "bool", "false",
            "A put is refused while QQQ trades above today's 09:30 open (a rising day). Calls unaffected."),
    Setting("TRADING_BAND_TOUCH_CALL_ABOVE_OPEN", "Band touch: no call while QQQ is below the session open", G_ENGINE, "bool", "false",
            "A call is refused while QQQ trades at or below today's 09:30 open (a falling day). Puts unaffected."),
    Setting("TRADING_BAND_TOUCH_CALL_TREND_MINUTES", "Band touch: QQQ uptrend lets a call skip ADDQ (min)", G_ENGINE, "int", "30",
            "0 = off. A call passes the ADDQ gate (the chasing filter still applies) when QQQ is above its price this many minutes ago "
            "AND above its 20-SMA (breadth can lag a rising index).", "min", 0, 240),
    Setting("TRADING_BAND_TOUCH_EXTREME_PCT", "Band touch: no chasing the day's extreme (%)", G_ENGINE, "float", "0",
            "0 = off. No call in the top this-many % of the day's range and no put in the bottom this-many %.",
            "%", 0, 50),
    Setting("TRADING_BAND_TOUCH_EXTREME_ADDQ_EXEMPT", "Band touch: strong breadth skips the extreme filter", G_ENGINE, "float", "0.15",
            "0 = off. When ADDQ is at or above +this for a call (or at or below -this for a put), the chasing filter "
            "does not apply: a strong trend keeps making new highs/lows.", "ratio", 0, 1),
    Setting("TRADING_BAND_TOUCH_EXTREME_MIN_RANGE", "Band touch: chasing filter min day range ($)", G_ENGINE, "float", "1.5",
            "The chasing filter waits until the day's range is at least this many dollars."),
    Setting("TRADING_BAND_TOUCH_PREMARKET", "Band touch: use pre-market bars", G_ENGINE, "bool", "true",
            "On: the 1-minute band and EMA9/SMA20 regime read bars from 04:00, so signals exist from the open."),
    Setting("TRADING_BAND_TOUCH_ADDQ_PARTIAL_MIN", "Band touch: ADDQ early-session minutes", G_ENGINE, "float", "5",
            "0 = off. Early in the session, compare ADDQ with the oldest reading once it is this many minutes old."),
    Setting("TRADING_BAND_TOUCH_VWAP_PARTIAL_MIN", "Band touch: VWAP early-session bars", G_ENGINE, "int", "5",
            "0 = off. Early in the session, use the VWAP slope over the bars that exist once there are this many."),
    Setting("TRADING_BAND_TOUCH_ADDQ_LEVEL", "Band touch: ADDQ level gate", G_ENGINE, "float", "0",
            "No put while net advancers/decliners (-1..+1) is above +this, no call while it is below "
            "-this. 0 = off. Replay (19 sessions) held up in both halves at 0.3.", "x basket", 0, 1),
    Setting("TRADING_BAND_TOUCH_CALLS_ON_FADE", "EMA modes: calls on the band fade", G_ENGINE, "bool", "false",
            "On (with EMA9 slope entries): puts come from the EMA signal, calls from a lower-band touch "
            "with the trend check. Lets a bounce be bought without taking regime calls."),
    Setting("TRADING_BAND_TOUCH_VWAP_SLOPE_BARS", "VWAP slope confirmation: window", G_ENGINE, "int", "0",
            "0 = off. Minutes over which the session VWAP's change is measured. A call needs "
            "VWAP rising by more than the size below, a put falling by that much. EMA modes only.",
            "min", 0, 60),
    Setting("TRADING_BAND_TOUCH_VWAP_SLOPE_MIN", "VWAP slope confirmation: size", G_ENGINE, "float", "0.03",
            "Dollars VWAP must move over the window.", "$", 0, 2),
    Setting("TRADING_BAND_TOUCH_ATM", "Strike placement: at the money", G_ENGINE, "bool", "true",
            "Off = in the money (now): long leg one width in the money, short at the money -- costs "
            "~70-75% of the width, profits on a small snap back. On = at the money: long at the "
            "money, short one width out -- cheaper and pays more on a big move, loses value if QQQ "
            "only drifts."),
    Setting("TRADING_BAND_TOUCH_MIN_PROFIT_PCT", "20-SMA exit: minimum profit", G_ENGINE, "float", "20",
            "The QQQ engine sells when QQQ is back at the 20-SMA only if the spread is up at least "
            "this much. Below it the trade keeps running to the take profit, the stop or 15:45. "
            "0 = sell at the 20-SMA whatever the profit.", "%", 0, 200),
    Setting("TRADING_ENGINE_TAKE_PROFIT_PCT", "QQQ engine take profit", G_ENGINE, "float", "40",
            "Sell the engine's QQQ spread once it is up this much (at the mid when 'Work orders "
            "from the mid' is on). Blank = sell only when QQQ is back at the 1-minute 20-SMA.",
            "%", 0, 500, allow_blank=True),
    # Section 271: protect a gain once the trade has been up enough.
    Setting("TRADING_ENGINE_PROFIT_LOCK_PCT", "Profit lock: sell if back to", G_ENGINE, "float", "20",
            "Once the engine's spread has been up the 'arms at' amount, sell if it falls back to "
            "this return (e.g. 15 = keep at least +15%). Catches a take profit that did not fill "
            "and then reversed. Blank = off.", "%", -50, 500, allow_blank=True),
    Setting("TRADING_ENGINE_PROFIT_LOCK_ARM_PCT", "Profit lock: arms at", G_ENGINE, "float", "30",
            "The return the spread must reach before the profit lock watches it. Blank = the "
            "take profit (no take profit set = the lock stays off).", "%", 0, 500, allow_blank=True),
    Setting("TRADING_ENGINE_EMA9_CUT", "EMA9 cut exit", G_ENGINE, "bool", "false",
            "Leave the spread when a closed 1-minute bar closes beyond the 9-EMA against it (below for a call, above "
            "for a put) and the return is at or above the minimum below. Off by default: replay only (17 sessions, "
            "formula-priced), +10 $/day at a 0% minimum, worse when it also cuts losers."),
    Setting("TRADING_ENGINE_EMA9_CUT_MIN_PCT", "EMA9 cut: minimum return", G_ENGINE, "float", "0",
            "The EMA9 cut only fires at or above this return. 0 = protect flat or winning trades; a negative value "
            "also cuts losers (the replay found that worse).", "%", -100, 100),
    Setting("TRADING_ORB_LIVE", "Live ORB (replaced, off)", G_ENGINE, "bool", "false",
            "The earlier opening-range breakout model, replaced by the 9-EMA pullback on 2026-12-22. Not used while "
            "the pullback switch is on. SIGNAL: a 5-minute close beyond the opening range on the same side of VWAP, "
            "subject to the ORB rows below. To go back, turn the pullback off and this on."),
    Setting("TRADING_ORB_LIVE_MAX_DEBIT", "Live model: max spread price", G_ENGINE, "float", "2.5",
            "No live entry if the spread asks more than this ($2.50 = $250 for one contract). Applies to the pullback "
            "and ORB.", "$", 0.5, 4),
    Setting("TRADING_ORB_LIVE_WIDTH", "Live model: spread width", G_ENGINE, "float", "2",
            "Dollar width of the live debit spread. Applies to the pullback and ORB. The pullback replay used 2.", "$", 1, 5),
    Setting("TRADING_ORB_LIVE_BACKSTOP_PCT", "Live model: stop loss", G_ENGINE, "float", "-60",
            "Sells when the spread has lost this much. The pullback model's only stop (with the force close); for ORB "
            "it backs up the range stop. Checked each cycle, so a fast move can fill worse.", "%", -100, -10),
    Setting("TRADING_ORB_FILTER_B", "Live ORB: quiet-day filter (B)", G_ENGINE, "bool", "true",
            "On: live ORB trades only when yesterday's high-low range was smaller than the 10-day average range (a compressed "
            "day). Off: any day with a signal can trade, leaving the VWAP-slope and ADDQ gates as the only quality checks."),
    Setting("TRADING_ORB_EMA9_CUT", "Live ORB: 9-EMA cut exit", G_ENGINE, "bool", "true",
            "On: a live ORB position is sold when a 1-minute close lands beyond the 9-EMA against it, at any return. Off: it "
            "is held to the structural stop (the far side of the opening range), the wide backstop, or the 15:45 force close."),
    Setting("TRADING_ORB_TREND_FILTER", "Live ORB: trade only with the daily trend", G_ENGINE, "bool", "false",
            "On: a call needs yesterday's close above its 10-day average close, a put needs it at or below, so ORB never "
            "shorts a rising market or buys a falling one. If the daily data is missing the entry is skipped. 60-session "
            "replay: trades with the trend +$23 each, against it +$2 each."),
    Setting("TRADING_ORB_RANGE_MIN", "ORB: opening range (minutes)", G_ENGINE, "int", "15",
            "Length of the opening range the ORB signal breaks out of, in minutes (multiple of 5). 15 is the original; a "
            "60-session replay favoured 60 but with few trades.", "min", 5, 60),
    Setting("TRADING_ORB_ENTRY_END", "ORB: signal window ends (ET)", G_ENGINE, "time", "10:45",
            "No new ORB signal from this time (shared by the preview scorecard and live ORB)."),
    Setting("TRADING_ORB_LIVE_LAST_ENTRY", "Live model: last entry (ET)", G_ENGINE, "time", "11:00",
            "No new live entry from this time. Applies to the pullback and ORB."),
    Setting("TRADING_ORB_VWAP_SLOPE_BARS", "ORB: VWAP slope gate (5-min bars)", G_ENGINE, "int", "0",
            "0 = off. Otherwise the session VWAP must have moved WITH the trade (up for a call, down for a put) by more than "
            "the size below over this many 5-minute bars. 12 = a net-rising VWAP for an hour.", "bars", 0, 48),
    Setting("TRADING_ORB_VWAP_SLOPE_MIN", "ORB: VWAP slope gate size", G_ENGINE, "float", "0",
            "Dollars the VWAP must move with the trade over the window above.", "$", 0, 5),
    Setting("TRADING_ORB_ADDQ_BARS", "ORB: ADDQ gate (5-min bars)", G_ENGINE, "int", "0",
            "0 = off. Otherwise net breadth (advancers - decliners) must have moved WITH the trade by more than the size "
            "below over this many 5-minute bars. A missing breadth reading blocks the entry.", "bars", 0, 24),
    Setting("TRADING_ORB_ADDQ_MIN", "ORB: ADDQ gate size", G_ENGINE, "float", "0",
            "Net-ratio change (-1..1 scale) the breadth must move with the trade over the window above.", "", 0, 1),
    Setting("TRADING_ORB_ADDQ_LEVEL", "ORB: ADDQ above/below zero", G_ENGINE, "bool", "false",
            "On: a call needs net breadth (advancers - decliners) above zero at the signal bar, a put needs it below zero. "
            "A missing breadth reading blocks the entry."),
    Setting("TRADING_ORB_BREAK_BUFFER", "ORB: breakout buffer", G_ENGINE, "float", "0",
            "A 5-minute close must clear the opening range by this much. 0 = any close outside. Needs a restart.", "$", 0, 5),
    Setting("TRADING_ORB_REQUIRE_EMA9", "ORB: require the 9-EMA", G_ENGINE, "bool", "false",
            "The breakout close must also be above the 9-EMA for a call, below for a put. Needs a restart."),
    Setting("TRADING_ORB_VOLUME_MULT", "ORB: breakout volume", G_ENGINE, "float", "0",
            "Breakout bar volume as a multiple of the average opening-range bar. In a 60-session replay 1.2 never passed. 0 = off. Needs a restart.", "x", 0, 5),
    Setting("TRADING_ORB_MAX_WIDTH_ATR", "ORB: widest opening range", G_ENGINE, "float", "0",
            "No trade when the opening range is over this share of the 14-day ATR (0.4 = 40%). 0 = off. Needs a restart.", "x", 0, 5),
    Setting("TRADING_ORB_TAKE_PROFIT_PCT", "ORB: take profit", G_ENGINE, "float", "0",
            "Sells an ORB spread once it has gained this much. 0 = off.", "%", 0, 200),
    Setting("TRADING_ORB_BREAKEVEN_ARM_PCT", "ORB: breakeven after", G_ENGINE, "float", "0",
            "Once up this much, an ORB spread is sold if it falls back to flat. 0 = off.", "%", 0, 200),
    Setting("TRADING_ORB_TIME_STOP_MIN", "ORB: time stop", G_ENGINE, "int", "0",
            "Sells an ORB spread that has not reached the breakeven gain after this many minutes. Needs breakeven on. 0 = off.", "min", 0, 390),
    Setting("TRADING_ORB_MIDPOINT_STOP", "ORB: midpoint stop", G_ENGINE, "bool", "false",
            "Sells when a 5-minute close falls back past the middle of the opening range."),
    Setting("TRADING_PULLBACK9_LIVE", "Live 9-EMA pullback (current model)", G_ENGINE, "bool", "false",
            "PULLBACK MODEL. BET: a trend resumes after a small dip. CHART: 5-minute, 10:00 to 15:30 ET. VARIABLES: session "
            "VWAP, 20 SMA and 9 EMA; no breadth or macro filter. Call: price above VWAP and the 20 SMA higher than 15 minutes "
            "ago, a bar dips to the 9 EMA and holds above VWAP, then a close back above the 9 EMA with the 9 EMA above the 20 "
            "SMA. Put is the mirror. TRADE: 2 contracts from 2027-01-04, at-the-money $2 spread; two trades, a 3rd and 4th only after wins. "
            "EXIT: +60%, back to flat after +25%, give back 30 points after +40%, -40%, or 15:35. REPLAY (58 sessions to "
            "2026-12-24, real option prices, 2c slippage): 154 trades, 49% won, EV +$1.80 a trade, +$272. The values on the "
            "other rows are what actually apply. Needs live orders on."),
    Setting("TRADING_PULLBACK9_MAX_TRADES", "Live model: trades per day", G_ENGINE, "int", "1",
            "Most entries the 9-EMA pullback may make in a day, calls and puts together, one position at a time. Each needs "
            "a new pullback. 0 = no limit.", "", 0, 50),
    Setting("TRADING_PULLBACK9_BONUS_TRADES", "Live model: extra trades after wins", G_ENGINE, "int", "0",
            "Further entries allowed only when every one of the day's first trades (the trades-per-day number) closed "
            "with a profit. 0 = none.", "", 0, 10),
    Setting("TRADING_PULLBACK9_CONTRACTS", "Live model: contracts per trade", G_ENGINE, "int", "1",
            "Spreads bought on each 9-EMA pullback entry. Each one adds the same gain and loss again. Fewer are bought "
            "if buying power covers fewer.", "", 1, 10),
    Setting("TRADING_PULLBACK9_TAKE_PROFIT_PCT", "Live model: take profit", G_ENGINE, "float", "0",
            "Sells a 9-EMA pullback spread once it has gained this much. Checked each cycle, so a brief spike can be missed. "
            "0 = off.", "%", 0, 200),
    Setting("TRADING_PULLBACK9_BREAKEVEN_ARM_PCT", "Live model: breakeven after", G_ENGINE, "float", "0",
            "Once a 9-EMA pullback spread has been up this much, it is sold at the bid if it falls back to flat. The fill "
            "can be slightly below what was paid. 0 = off.", "%", 0, 200),
    Setting("TRADING_PULLBACK9_RATCHET_ARM_PCT", "Live model: ratchet after", G_ENGINE, "float", "0",
            "Once a 9-EMA pullback spread has been up this much, it is sold if it gives back the ratchet's points "
            "from its best return. The floor rises with the peak: with 40 and 30, a peak of 55% sells at 25%. 0 = off.",
            "%", 0, 200),
    Setting("TRADING_PULLBACK9_RATCHET_GIVEBACK_PCT", "Live model: ratchet give-back", G_ENGINE, "float", "30",
            "Points of return below the peak at which an armed ratchet sells. Checked each cycle, so a fast drop can "
            "fill lower.", "%", 0, 100),
    Setting("TRADING_WIN_TO_CONTINUE", "Live models: more trades only after a win", G_ENGINE, "bool", "false",
            "On: after a model's free trades, it trades again only if the one before won, up to its trades per day. "
            "A breakeven exit is not a win. Each model counts only its own trades. Off: every model may take its "
            "trades per day whatever the results.", ""),
    Setting("TRADING_PULLBACK9_FREE_TRADES", "Live model: free trades", G_ENGINE, "int", "2",
            "Trades this model may take whatever their results. After that, another only if the one before won, up to its trades per day. 1 = the second trade needs a winning first.", "", 1, 20),
    Setting("TRADING_SQUEEZE_FREE_TRADES", "Live squeeze: free trades", G_ENGINE, "int", "1",
            "Trades this model may take whatever their results. After that, another only if the one before won, up to its trades per day. 1 = the second trade needs a winning first.", "", 1, 20),
    Setting("TRADING_BAND_TOUCH_FREE_TRADES", "Band touch: free trades", G_ENGINE, "int", "2",
            "Trades this model may take whatever their results. After that, another only if the one before won, up to its trades per day. 1 = the second trade needs a winning first.", "", 1, 20),
    Setting("TRADING_SIDE_BY_SIDE", "Live models: run side by side", G_ENGINE, "bool", "false",
            "Off: one position at a time, and the squeeze enters only when nothing is held. On: the squeeze holds its "
            "own spread beside the pullback's, each with its own exits, so up to two spreads are open and both can "
            "be in the same direction. An entry that would buy the option the other spread sold, or sell the one it "
            "bought, is skipped. One entry order a cycle. Needs buying power for both.", ""),
    Setting("TRADING_SQUEEZE_RATCHET_ARM_PCT", "Live squeeze: ratchet after", G_ENGINE, "float", "0",
            "Once a squeeze spread has been up this much, it is sold if it gives back the ratchet's points from its "
            "best return. The floor rises with the peak: with 50 and 20, a peak of 90% sells at 70%. 0 = off.",
            "%", 0, 200),
    Setting("TRADING_SQUEEZE_RATCHET_GIVEBACK_PCT", "Live squeeze: ratchet give-back", G_ENGINE, "float", "20",
            "Points of return below the peak at which an armed ratchet sells. Checked each cycle, so a fast drop can "
            "fill lower.", "%", 0, 100),
    Setting("TRADING_SQUEEZE_ENTRY_EXTRA", "Live squeeze: pay above the ask", G_ENGINE, "float", "0",
            "The squeeze entry is sent at once, as a limit this far above the ask, and fills at the best price offered. "
            "0 = start at the mid and stop at the ask.", "$", 0, 0.10),
    Setting("TRADING_SQUEEZE_CONTRACTS", "Live squeeze: contracts per trade", G_ENGINE, "int", "1",
            "Spreads bought on each squeeze entry. Each one adds the same gain and loss again. Fewer are bought "
            "if buying power covers fewer.", "", 1, 10),
    Setting("TRADING_SQUEEZE_MAX_TRADES", "Live squeeze: trades per day", G_ENGINE, "int", "2",
            "Most squeeze entries in one day. Only filled orders count. It also stops after two losses. 0 = no limit.",
            "", 0, 10),
    Setting("TRADING_SQUEEZE_LIVE", "Live squeeze (second model)", G_ENGINE, "bool", "false",
            "SQUEEZE MODEL. BET: a quiet, tight range breaks into a bigger move. CHART: 5-minute, 10:30 to 14:30 ET. "
            "VARIABLES: Bollinger Bands (20, 2 SD) inside Keltner Channels (20 EMA, 2.0 x ATR) for 5 bars, then a close "
            "outside the band on the same side of session VWAP; no breadth or macro filter. TRADE: 1 contract, "
            "at-the-money $2 spread; one trade, each further one only after a win, up to 4. EXIT: +100%, back "
            "to flat after +25%, give back 40 points after +50%, -40%, or 15:35. REPLAY (58 sessions to 2026-12-24, real "
            "option prices, 2c slippage): 30 trades, 53% won, EV +$9.40 a trade, +$283. Few trades, so least certain. "
            "Needs live orders on."),
    Setting("TRADING_PDHL_LIVE", "Live PDHL (prior-day high/low breakout)", G_ENGINE, "bool", "false",
            "Trade the prior-day high/low breakout the preview scores: 1 contract, one try a day until 14:00 ET, a signal "
            "no older than 10 minutes, an underlying stop of 0.20 x the 10-day ATR from the signal close, held to the force "
            "close. Needs live orders on and buying power. OFF by default: the evidence is an in-sample, formula-priced "
            "replay plus one forward session."),
    Setting("TRADING_PDHL_LIVE_MAX_DEBIT", "Live PDHL: max spread price", G_ENGINE, "float", "1.5",
            "No live PDHL entry if the spread asks more than this ($1.50 = $150 for one contract).", "$", 0.3, 4),
    Setting("TRADING_PDHL_LIVE_WIDTH", "Live PDHL: spread width", G_ENGINE, "float", "2",
            "Dollar width of the live PDHL spread. 2 is what the preview scores.", "$", 1, 5),
    Setting("TRADING_PDHL_LIVE_BACKSTOP_PCT", "Live PDHL: backstop stop", G_ENGINE, "float", "-60",
            "A wide percentage stop for a dead data feed. The real stop is on the underlying.", "%", -100, -10),
    Setting("TRADING_MID_ORDERS", "Work orders from the mid", G_ENGINE, "bool", "true",
            "Entries (QQQ engine and the stock books) rest at the spread's mid and are skipped if "
            "they do not fill. QQQ exits (take profit, 20-SMA target, and stops when 'stops at the "
            "mid too' is on) post at the mid and retry each minute. The force close always sells "
            "at the bid/ask."),
    Setting("TRADING_MID_ENTRY_MAX_STEPS", "Mid order: entry re-prices", G_ENGINE, "int", "3",
            "Entries (QQQ engine and the stock books): re-prices toward the ask after the mid. "
            "0 = the mid only; an entry that does not fill there is not taken.", "", 0, 10),
    Setting("TRADING_MID_ENTRY_WAIT_SECONDS", "Mid order: entry wait", G_ENGINE, "float", "20",
            "Seconds an entry rests at each price before it is cancelled.", "s", 2, 30),
    Setting("TRADING_QUOTE_RECORDER", "Record the spread quotes each cycle", G_ENGINE, "bool", "true",
            "Writes the real bid/ask of the call and put spread the engine would trade to quotes.jsonl, "
            "so the replay can be priced from real quotes. Never changes a trade."),
    Setting("TRADING_MID_STEP", "Mid order: step", G_ENGINE, "float", "0.02",
            "How much each re-price moves toward the bid/ask, per spread.", "$", 0.01, 0.50),
    Setting("TRADING_MID_STEP_SECONDS", "Mid order: wait per step", G_ENGINE, "float", "6",
            "Seconds each price is left working before it is cancelled and re-priced.", "s", 2, 20),
    Setting("TRADING_MID_MAX_STEPS", "Mid order: exit re-prices", G_ENGINE, "int", "3",
            "Exit re-prices toward the bid/ask after the mid. 0 = the mid only.", "", 0, 10),
    Setting("TRADING_MID_STOPS", "Mid order: stops at the mid too", G_ENGINE, "bool", "true",
            "Stop-loss exits are posted at the mid like profit exits. An unfilled stop is re-posted "
            "at the new mid every cycle until it fills. The 15:45 force close always sells at the bid/ask."),
    Setting("TRADING_MID_EXIT_FALLBACK", "Mid order: exits may cross to the bid/ask", G_ENGINE, "bool", "true",
            "On: an exit that does not fill at the mid ends with an order at the bid/ask. Off: it "
            "waits and retries at the next cycle's mid."),
    Setting("TRADING_MID_BUDGET_SECONDS", "Mid order: time limit", G_ENGINE, "float", "25",
            "Wall-clock limit for the whole ladder. Keep well under 60: the next cycle starts a "
            "minute later.", "s", 5, 40),
    Setting("TRADING_WIN_COOLDOWN_MINUTES", "Wait after a win", G_ENGINE, "float", "0",
            "Minutes before the engine re-enters after a profitable exit, either direction. 0 = the "
            "next cycle.", "min", 0, 240),
    Setting("TRADING_REENTRY_COOLDOWN_MINUTES", "Wait after a loss", G_ENGINE, "float", "5",
            "Minutes before the engine re-enters the side that just stopped out.",
            "min", 0, 240),
    # --- 0DTE exit ladder (trading_engine/orphans.py) -----------------------
    # Stop and profit first: the rows a manual 0DTE trade is managed by.
    Setting("TRADING_ORPHAN_STOP_PCT", "Stop loss", G_0DTE, "float", "-25",
            "Close a debit spread when its return on cost falls to this.",
            "%", -100, 0),
    Setting("TRADING_ORPHAN_STOP_CONFIRM_MINUTES", "Stop confirmation", G_0DTE, "float", "2",
            "Minutes the stop level must hold before it fires. 0 = sell on the first reading past the stop.",
            "min", 0, 30),
    Setting("TRADING_ORPHAN_TARGET_RETURN_PCT", "Profit target (return on cost)", G_0DTE, "float", "0",
            "Sell once the spread is worth this % more than you paid (sold at the mid when "
            "'Profit exits sell at the mid' is on). Held back only while the drag guard (Max drag) "
            "says the sale would give away too much intrinsic on a deep in-the-money spread. "
            "0 disables; the 0DTE picker sizes entries against 30 when unset.",
            "%", 0, 500),
    # Section 271.
    Setting("TRADING_ORPHAN_PROFIT_LOCK_PCT", "Profit lock: sell if back to", G_0DTE, "float", "",
            "Same-day stock and manual spreads: once the spread has been up the 'arms at' amount, "
            "sell if its market price falls back to this return (e.g. 15 = keep at least +15%). "
            "Catches a profit target that did not fill and then reversed. Blank = off.",
            "%", -50, 500, allow_blank=True),
    Setting("TRADING_ORPHAN_PROFIT_LOCK_ARM_PCT", "Profit lock: arms at", G_0DTE, "float", "",
            "The return the spread must reach before the profit lock watches it. Blank = the "
            "profit target (no target set = the lock stays off).", "%", 0, 500, allow_blank=True),
    Setting("TRADING_STOP_CONFIRM_TOTAL", "Stop confirmation counts total minutes", G_0DTE, "bool",
            "true",
            "Off: the stop confirmation needs minutes IN A ROW past the stop, and one reading back "
            "above the stop starts it over. On: every minute past the stop counts and a recovery "
            "only pauses the count. Applies to the QQQ engine and to same-day stock and manual "
            "spreads."),
    Setting("TRADING_WEEKLY_LIVE", "Weekly CRWV live trading", G_ENGINE, "bool", "false",
            "The weekly shadow book places REAL orders for the symbols and variants it is allowed to trade "
            "(CRWV call at present). Off = it only records. Independent of the bucket switches."),
    Setting("TRADING_ORPHAN_STALL_ARM", "Stall starts watching at", G_0DTE, "float", "0",
            "The same-day stall only watches once the peak gain reaches this. After that every "
            "new high resets the watch to that level (a local max) and restarts the stall window. "
            "0 = watch from any gain.", "%", 0, 500),
    Setting("TRADING_ORPHAN_STALL_MINUTES", "Stall window", G_0DTE, "float", "0",
            "Close a winner that has not made a new peak for this long. 0 disables.",
            "min", 0, 240),
    Setting("TRADING_ORPHAN_STALL_GIVEBACK_PCT", "Stall give-back (points)", G_0DTE, "float", "0",
            "Give-back from peak, in return points, that also fires the stall.",
            "pts", 0, 200),
    Setting("TRADING_ORPHAN_STALL_MIN_GAIN_PCT", "Stall minimum gain", G_0DTE, "float", "8",
            "The stall only exits if the mark books at least this much. 0 = any gain.",
            "%", 0, 100),
    Setting("TRADING_ORPHAN_STOP_RESPECTS_INTRINSIC", "Stop waits while it pays at expiry", G_0DTE, "bool", "true",
            "Hold the stop off while the spread would still pay more than its cost at expiry. "
            "false = a plain stop on the price: at the stop level, it sells."),
    Setting("TRADING_ORPHAN_CREDIT_STOP_PCT", "Credit stop", G_0DTE, "float", "-600",
            "Stop for credit structures, as % of the credit collected.",
            "%", -2000, 0),
    Setting("TRADING_ORPHAN_CEILING", "Ceiling (fraction of width)", G_0DTE, "float", "0.90",
            "Close when the mark reaches this share of the spread width.",
            "x width", 0, 1),
    Setting("TRADING_ORPHAN_ASK", "Ask mode (resting sell limit)", G_0DTE, "bool", "false",
            "On a pinned 0DTE spread, rest a sell at the start fraction of width; step it "
            "down only while the underlying is under its session VWAP. Loss rules stay live."),
    Setting("TRADING_ORPHAN_ASK_START_WIDTH", "Ask starts at (x width)", G_0DTE, "float", "0.88",
            "The resting sell's first price, as a share of width.", "x width", 0.5, 1),
    Setting("TRADING_ORPHAN_ASK_FLOOR_WIDTH", "Ask floor (x width)", G_0DTE, "float", "0",
            "Lowest price the ask steps down to. 0 = the profit target level (entry x (1 + target)), "
            "which leaves NO ask when that is above the width.", "x width", 0, 1),
    Setting("TRADING_ORPHAN_ASK_STEP", "Ask step", G_0DTE, "float", "0.10",
            "How much each step lowers the ask.", "$", 0.01, 5),
    Setting("TRADING_ORPHAN_ASK_STEP_MINUTES", "Ask step interval", G_0DTE, "float", "3",
            "Minutes between steps (only while under VWAP).", "min", 1, 60),
    Setting("TRADING_ORPHAN_ASK_VWAP_FROM", "Ask steps from", G_0DTE, "time", "09:40",
            "No stepping before this time (ET)."),
    Setting("TRADING_ORPHAN_ASK_CANCEL_BY", "Ask withdrawn at", G_0DTE, "time", "15:40",
            "The ask is cancelled at this time (ET) and the flatten takes over."),
    Setting("TRADING_ORPHAN_STRIKE_GUARD", "Short-strike guard", G_0DTE, "bool", "false",
            "Close a same-day debit spread when the underlying is through the SHORT strike and "
            "under a VWAP moving against it for the guard minutes. Resets on a bounce."),
    Setting("TRADING_ORPHAN_STRIKE_GUARD_MINUTES", "Short-strike guard minutes", G_0DTE, "float", "3",
            "Continuous minutes through the strike under an adverse VWAP before it closes.",
            "min", 1, 30),
    Setting("TRADING_ORPHAN_STRIKE_GUARD_BUFFER", "Short-strike guard buffer", G_0DTE, "float", "0",
            "Points past the short strike before the clock starts (0 = at the strike).",
            "pts", 0, 50),
    Setting("TRADING_ORPHAN_PROFIT_LOCK_WIDTH", "Profit lock (x width over cost)", G_0DTE, "float", "0",
            "Once the spread's market price reaches cost + this share of width, sell if it falls "
            "back to that level (0.10 on a 10-wide @ 6.33 = 7.33). 0 disables.", "x width", 0, 1),
    Setting("TRADING_ORPHAN_UNDER_STOP", "Underlying stop (break-even line)", G_0DTE, "bool", "false",
            "Close a same-day debit when the UNDERLYING is past break-even (long strike +/- entry) "
            "plus the cushion, under an adverse VWAP, for the minutes below. Resets on a bounce."),
    Setting("TRADING_ORPHAN_UNDER_STOP_MINUTES", "Underlying stop minutes", G_0DTE, "float", "2",
            "Continuous minutes past the line before it closes.", "min", 1, 30),
    Setting("TRADING_ORPHAN_UNDER_STOP_CUSHION", "Underlying stop cushion", G_0DTE, "float", "0",
            "Points on the profitable side of break-even where the line sits (0 = at break-even).",
            "pts", 0, 50),
    Setting("TRADING_ORPHAN_UNDER_STOP_CUSHION_WIDTH", "Underlying stop cushion (x width)", G_0DTE, "float", "0",
            "Cushion as a fraction of width (0.10 = 1 point on a 10-wide spread); the larger of "
            "this and the points cushion applies.", "x width", 0, 1),
    Setting("TRADING_ORPHAN_UNDER_STOP_ARM_FIRST", "Underlying stop arms first", G_0DTE, "bool", "false",
            "Watch only once the underlying has been on the profitable side of the line since the "
            "position opened or was averaged."),
    Setting("TRADING_ORPHAN_PREARM_STOP_PCT", "Stop before armed", G_0DTE, "float", "0",
            "Mark stop used until the underlying stop arms (a fresh fill marks down by the bid-ask "
            "gap). 0 = the ordinary stop.", "%", -100, 0),
    Setting("TRADING_ORPHAN_UNDER_STOP_REQUIRE_TAPE", "Underlying stop needs adverse VWAP", G_0DTE, "bool", "true",
            "Only count minutes when the underlying is also under a VWAP moving against the spread."),
    Setting("TRADING_ORPHAN_PROFIT_EXIT_AT_MID", "Profit exits sell at the mid", G_0DTE, "bool", "false",
            "Stall, profit lock and target exits are priced at the spread mid instead of the "
            "bid/ask natural. An unfilled mid order is cancelled and re-priced next minute, so it "
            "never blocks the stop. Stops and the flatten always sell at the natural."),
    Setting("TRADING_ORPHAN_STALL_ON_MARK", "Stall watches the sale price", G_0DTE, "bool", "false",
            "true = the start level, the peak, the stall window and the give-back are all measured on "
            "what the spread would SELL for now, and the extrinsic-drag guard does not hold the exit "
            "back. It still never sells below the stall minimum gain. false = measured on intrinsic "
            "(moves with the underlying; a deep in-the-money spread can show +40% it cannot sell for)."),
    Setting("TRADING_ORPHAN_STALL_GIVEBACK_BAND", "Stall give-back (share of band)", G_0DTE, "float", "0",
            "Give-back as a fraction of the profit band (width − entry). "
            "Takes priority over the points give-back when above 0.",
            "x band", 0, 1),
    Setting("TRADING_ORPHAN_STALL_GIVEBACK_FRACTION", "Stall give-back (share of peak)", G_0DTE, "float", "0",
            "Give-back as a fraction of the peak gain. 0 disables.",
            "x peak", 0, 1),
    Setting("TRADING_ORPHAN_OTM_STOP", "OTM stop", G_0DTE, "bool", "true",
            "Close a debit spread as soon as it is out of the money (intrinsic 0)."),
    Setting("TRADING_ORPHAN_SLOW_STOP_PCT", "Slow stop", G_0DTE, "float", "0",
            "A second stop that needs the slow-stop window to confirm. 0 disables.",
            "%", -100, 0),
    Setting("TRADING_ORPHAN_SLOW_STOP_MINUTES", "Slow stop window", G_0DTE, "float", "30",
            "Minutes the slow stop must hold.", "min", 0, 240),
    Setting("TRADING_ORPHAN_HOLD_UNTIL", "No loss-taking before", G_0DTE, "time", "",
            "Exit rules wait until this time (ET). Blank = act from the open.",
            allow_blank=True),
    Setting("TRADING_ORPHAN_FORCE_CLOSE", "Force close at", G_0DTE, "time", "15:45",
            "Same-day positions are flattened at this time (ET)."),

    # --- Weekly / later-expiry ladder (orphans.py) --------------------------
    Setting("TRADING_ORPHAN_LATER_STOP_PCT", "Stop loss", G_WEEKLY, "float", "0",
            "Stop for positions not expiring today. 0 disables.", "%", -100, 0),
    Setting("TRADING_ORPHAN_LATER_STOP_MINUTES", "Stop confirmation", G_WEEKLY, "float", "15",
            "Minutes the weekly stop must hold.", "min", 0, 240),
    Setting("TRADING_ORPHAN_LATER_STOP_PCT_1D", "Stop loss, 1 day left", G_WEEKLY, "float", "-30",
            "The scaled stop on the day before expiry.", "%", -100, 0),
    Setting("TRADING_ORPHAN_LATER_STOP_MINUTES_1D", "Stop confirmation, 1 day left", G_WEEKLY, "float", "5",
            "", "min", 0, 240),
    Setting("TRADING_ORPHAN_LATER_SCALE_DAYS", "Scaling span (sessions)", G_WEEKLY, "int", "5",
            "Sessions over which the weekly stop/stall slide from the full-week to the 1-day values. "
            "2 = a step: full-week values with 2+ sessions left, 1-day values on the last day.", "", 2, 10),
    Setting("TRADING_ORPHAN_LATER_STALL_ARM", "Stall arms at", G_WEEKLY, "float", "10",
            "The weekly stall only watches once the gain reaches this.", "%", 0, 500),
    Setting("TRADING_ORPHAN_LATER_STALL_MINUTES", "Stall window", G_WEEKLY, "float", "15",
            "Minutes without a new peak before the armed stall fires.", "min", 0, 480),
    Setting("TRADING_ORPHAN_LATER_STALL_GIVEBACK", "Stall give-back (points)", G_WEEKLY, "float", "3.3",
            "Give-back from peak, in return points.", "pts", 0, 200),
    Setting("TRADING_ORPHAN_LATER_STALL_GIVEBACK_ATR", "Stall give-back (ATR)", G_WEEKLY, "float", "0",
            "Give-back in ATR of the underlying. Above 0 it replaces the points give-back.",
            "ATR", 0, 5),
    Setting("TRADING_ORPHAN_LATER_STALL_GIVEBACK_BAND", "Stall give-back (share of band)", G_WEEKLY, "float", "0",
            "Weekly band give-back. Unset = follows the 0DTE band setting.",
            "x band", 0, 1),
    Setting("TRADING_ORPHAN_LATER_TARGET_PCT", "Target (fraction of width)", G_WEEKLY, "float", "0",
            "Close a weekly when it reaches this share of width. 0 disables.",
            "x width", 0, 1),
    Setting("TRADING_ORPHAN_MAX_DRAG_WIDTH", "Max extrinsic drag", G_WEEKLY, "float", "0.15",
            "Refuse a profit exit that forfeits more than this share of width in extrinsic.",
            "x width", 0, 1),
    Setting("TRADING_ORPHAN_LATER_HOLD_UNTIL", "No loss-taking before", G_WEEKLY, "time", "",
            "Weekly opening quiet period (ET). Blank = same as the 0DTE setting.",
            allow_blank=True),

    # --- Section 246: where the long strike sits (entries) --------------------
    Setting("TRADING_PICK_LONG_MIN_ATR", "Long strike from (ATR)", G_PICK0, "float", "",
            "0DTE stocks: the long strike may sit this far out of the money at most, in the stock's daily ATR "
            "(negative = out of the money, 0 = at the money). On MU (ATR ~$45) -0.25 is ~$11 out. Blank = no limit. Mirrored for puts.",
            "ATR", -3, 3, allow_blank=True),
    Setting("TRADING_PICK_LONG_MAX_ATR", "Long strike to (ATR)", G_PICK0, "float", "",
            "0DTE stocks: the long strike may sit this far IN the money at most, in daily ATR. Blank = no limit.",
            "ATR", -3, 5, allow_blank=True),
    Setting("TRADING_PICK_MAX_EXTRINSIC", "Max time value (share of premium)", G_PICK0, "float", "25",
            "0DTE stocks: refuse a spread whose premium is more than this % time value. 25 forces deep in-the-money "
            "spreads; with the long-strike band set, 100 lets the band decide.", "%", 0, 100),
    Setting("TRADING_PICK_MAX_SHORT_ATR", "Short strike at most (ATR out)", G_PICK0, "float", "0.40",
            "0DTE stocks: the short strike may sit at most this many daily ATR from spot. A wider spread needs more "
            "(MU 1110 vs 1082 is ~0.6).", "ATR", 0, 3),
    Setting("TRADING_PICK_MAX_TARGET_ATR", "Target within (ATR)", G_PICK0, "float", "0.30",
            "0DTE stocks: the +target must be reachable within this many daily ATR of movement.", "ATR", 0, 3),
    Setting("TRADING_WEEKLY_MIN_ENTRY_WIDTH", "Weekly min entry (x width)", G_ENTRY, "float", "0.20",
            "3-day and 7-day: cheapest debit accepted, as a share of width.", "x width", 0, 1),
    Setting("TRADING_WEEKLY_MAX_ENTRY_WIDTH", "Weekly max entry (x width)", G_ENTRY, "float", "0.75",
            "3-day and 7-day: dearest debit accepted, as a share of width.", "x width", 0, 1),
    # --- Section 243: 3-day and 7-day spreads, each with its own settings ------
    Setting("TRADING_WEEKLY_LONG_MIN_DAYS", "7-day means bought this many days out", G_W7, "int", "5",
            "A weekly bought at least this many calendar days before expiry uses the 7-day settings for "
            "its whole life; fewer uses the 3-day settings. Expiry day always uses the 0DTE settings.", "days", 3, 10),
    Setting("TRADING_W3_LONG_MIN_ATR", "Long strike from (ATR)", G_W3, "float", "",
            "3-day entries: the long strike may sit this far out of the money at most, in the stock's daily ATR "
            "(negative = out of the money, 0 = at the money). -0.15..+0.25 keeps it near the money. Blank = no limit. Mirrored for puts.",
            "ATR", -3, 3, allow_blank=True),
    Setting("TRADING_W3_LONG_MAX_ATR", "Long strike to (ATR)", G_W3, "float", "",
            "3-day entries: the long strike may sit this far IN the money at most, in daily ATR. Blank = no limit.",
            "ATR", -3, 5, allow_blank=True),
    Setting("TRADING_W3_STOP_PCT", "Stop loss", G_W3, "float", "",
            "3-day spread: stop on return. Blank = the shared weekly stop (scaled by days left).", "%", -100, 0, allow_blank=True),
    Setting("TRADING_W3_STOP_MINUTES", "Stop confirmation", G_W3, "float", "",
            "Minutes the stop level must hold. Blank = shared weekly value.", "min", 0, 240, allow_blank=True),
    Setting("TRADING_W3_TARGET_RETURN_PCT", "Profit booking (return on cost)", G_W3, "float", "",
            "Sell at this return on cost. Blank = the 0DTE group's profit target, which also applies to weeklies.",
            "%", 0, 500, allow_blank=True),
    Setting("TRADING_W3_TARGET_WIDTH", "Max profit close (share of width)", G_W3, "float", "",
            "Sell once the spread is worth this share of its width. Blank = shared weekly target.",
            "x width", 0, 1, allow_blank=True),
    Setting("TRADING_W3_STALL_ARM", "Stall starts watching at", G_W3, "float", "",
            "The weekly stall watches once the gain reaches this. Blank = shared weekly value.", "%", 0, 500, allow_blank=True),
    Setting("TRADING_W3_STALL_MINUTES", "Stall window", G_W3, "float", "",
            "Minutes without a new peak before the stall fires. Blank = shared weekly value.", "min", 0, 480, allow_blank=True),
    Setting("TRADING_W3_FLATTEN", "Flatten at end of day", G_W3, "bool", "false",
            "Close 3-day spreads every day at the flatten time instead of holding them overnight."),
    Setting("TRADING_W3_FLATTEN_AT", "Flatten time", G_W3, "time", "15:45",
            "When the end-of-day flatten closes them (ET)."),
    Setting("TRADING_W7_LONG_MIN_ATR", "Long strike from (ATR)", G_W7, "float", "",
            "7-day entries: the long strike may sit this far out of the money at most, in the stock's daily ATR "
            "(negative = out of the money, 0 = at the money). -0.25..+0.25 keeps it near the money. Blank = no limit. Mirrored for puts.",
            "ATR", -3, 3, allow_blank=True),
    Setting("TRADING_W7_LONG_MAX_ATR", "Long strike to (ATR)", G_W7, "float", "",
            "7-day entries: the long strike may sit this far IN the money at most, in daily ATR. Blank = no limit.",
            "ATR", -3, 5, allow_blank=True),
    Setting("TRADING_W7_STOP_PCT", "Stop loss", G_W7, "float", "",
            "7-day spread: stop on return. Blank = the shared weekly stop (scaled by days left).", "%", -100, 0, allow_blank=True),
    Setting("TRADING_W7_STOP_MINUTES", "Stop confirmation", G_W7, "float", "",
            "Minutes the stop level must hold. Blank = shared weekly value.", "min", 0, 240, allow_blank=True),
    Setting("TRADING_W7_TARGET_RETURN_PCT", "Profit booking (return on cost)", G_W7, "float", "",
            "Sell at this return on cost. Blank = the 0DTE group's profit target, which also applies to weeklies.",
            "%", 0, 500, allow_blank=True),
    Setting("TRADING_W7_TARGET_WIDTH", "Max profit close (share of width)", G_W7, "float", "",
            "Sell once the spread is worth this share of its width. Blank = shared weekly target.",
            "x width", 0, 1, allow_blank=True),
    Setting("TRADING_W7_STALL_ARM", "Stall starts watching at", G_W7, "float", "",
            "The weekly stall watches once the gain reaches this. Blank = shared weekly value.", "%", 0, 500, allow_blank=True),
    Setting("TRADING_W7_STALL_MINUTES", "Stall window", G_W7, "float", "",
            "Minutes without a new peak before the stall fires. Blank = shared weekly value.", "min", 0, 480, allow_blank=True),
    Setting("TRADING_W7_FLATTEN", "Flatten at end of day", G_W7, "bool", "false",
            "Close 7-day spreads every day at the flatten time instead of holding them overnight."),
    Setting("TRADING_W7_FLATTEN_AT", "Flatten time", G_W7, "time", "15:45",
            "When the end-of-day flatten closes them (ET)."),

    # --- Account --------------------------------------------------------------
    Setting("TRADING_ACCOUNT_FLOOR", "Account floor", G_ACCOUNT, "float", "0",
            "Flatten EVERYTHING when equity falls to this. 0 disables.", "$", 0, 1_000_000),
    Setting("TRADING_ACCOUNT_FLOOR_PCT", "Account floor (% of funds)", G_ACCOUNT, "float", "0.20",
            "Flatten EVERYTHING when account equity falls to this share of the funds "
            "(position budget), e.g. 0.20 = 20%. Follows the budget when you top up. "
            "Replaces the dollar floor while above 0; 0 falls back to it.", "x funds", 0, 1),
    Setting("TRADING_MAX_DAILY_LOSS_PCT", "Daily loss limit", G_ACCOUNT, "float", "0",
            "QQQ engine: no new entries once today's realised losses reach this share of "
            "session-start equity (0.06 = 6%). Open positions are still managed.", "x equity", 0, 0.5),
    Setting("TRADING_MAX_DAILY_LOSS_DOLLARS", "Daily loss limit ($)", G_ACCOUNT, "float", "0",
            "Whole account: once today's closed trades, all models together, are down this many dollars, no model opens "
            "a new trade until the next day. Open positions are still managed, so the day can end lower. 0 = off.",
            "$", 0, 100000),
    Setting("TRADING_DAILY_LOSS_FROM_PEAK", "Daily loss limit: from the day's high", G_ACCOUNT, "bool", "false",
            "On: the dollar limit counts the fall from the day's highest result, so after a good run it protects the gain "
            "(up 700 with a 200 limit stops new trades at 500). Off: counted from the start of the day. Closed trades only.", ""),
    Setting("TRADING_EQUITY_SINCE", "Equity base: count P&L since (YYYYMMDD)", G_ACCOUNT, "int", "0",
            "QQQ engine sizing: only realised P&L closed on or after this date counts toward equity "
            "(20261126 = start fresh on that day). 0 = all history. No trade rows are deleted.", "date", 0, 99991231),
    Setting("TRADING_MAX_DAILY_LOSS_FUNDS_PCT", "Daily loss stop (% of funds)", G_ACCOUNT, "float", "0",
            "QQQ engine: no new entries once today's realised losses reach this share of the funds "
            "(position budget), whatever the equity (0.30 = 30%). 0 disables. "
            "Open positions are still managed.", "x funds", 0, 1),

    # --- Entries (scripts/dte0_trade.py) -------------------------------------
    Setting("TRADING_DTE0_MAX_ROTATIONS", "Max rotations", G_ENTRY, "int", "3",
            "New entries allowed per day after exits.", "", 0, 20),
    Setting("TRADING_DTE0_ROTATE_COOLDOWN_MIN", "Rotation cooldown", G_ENTRY, "float", "30",
            "Minutes between an exit and the next rotation entry.", "min", 0, 240),
    Setting("TRADING_DTE0_ROTATE_CUTOFF", "Rotation cutoff", G_ENTRY, "time", "13:30",
            "No new rotation entries after this time (ET)."),
    Setting("TRADING_WEEKLY_ROTATE_CUTOFF", "Weekly entry cutoff", G_ENTRY, "time", "15:30",
            "No new weekly-book entries after this time (ET). The 0DTE rotation cutoff above does "
            "not apply to weeklies."),
    Setting("TRADING_PICK_MIN_ENTRY_WIDTH", "0DTE min entry (×width)", G_ENTRY, "float", "0.30",
            "Cheapest debit accepted, as a share of width.", "x width", 0, 1),
    Setting("TRADING_PICK_MAX_ENTRY_WIDTH", "0DTE max entry (×width)", G_ENTRY, "float", "0.75",
            "Dearest debit accepted, as a share of width.", "x width", 0, 1),
    Setting("TRADING_PICK_MIN_SHORT_PAYS_PCT", "Short leg must pay (both books)", G_ENTRY, "float", "10",
            "Reject a debit spread whose short-leg bid is under this % of the long leg's ask "
            "(a worthless short makes it a long call). 0 disables.", "%", 0, 60),
    Setting("TRADING_WEEKLY_MIN_PWIN", "Weekly min Pwin", G_ENTRY, "float", "0.45",
            "Weekly picks need at least this win probability.", "", 0, 1),
)

# SECTION 261: THE BOOK CARDS. Every book shows the same core rows, in the same
# order and with the same labels (orders 10..70); QQQ adds its band details at
# 41-45 because band touch is its only entry. Everything not listed here is an
# Advanced row on the settings page. Labels here replace the REGISTRY label.
_CORE = ("On / off", "Budget", "Entries per day", "Bollinger band",
         "Stop loss", "Stop confirmation", "Take profit")
_CARDS: dict[str, tuple] = {
    "qqq": ("TRADING_BUCKET_QQQ_0DTE", "TRADING_POSITION_BUDGET", "TRADING_MAX_ENTRIES_QQQ_0DTE",
            "TRADING_BAND_TOUCH_PERIOD", "TRADING_ENGINE_STOP_PCT", "TRADING_STOP_CONFIRM_MINUTES",
            "TRADING_ENGINE_TAKE_PROFIT_PCT"),
    "s0": ("TRADING_BUCKET_STOCK_0DTE", "TRADING_DTE0_MAX_BUDGET", "TRADING_MAX_ENTRIES_STOCK_0DTE",
           "TRADING_BOLLINGER_GATE_DTE0", "TRADING_ORPHAN_STOP_PCT", "TRADING_ORPHAN_STOP_CONFIRM_MINUTES",
           "TRADING_ORPHAN_TARGET_RETURN_PCT"),
    "w3": ("TRADING_BUCKET_STOCK_W3", "TRADING_W3_MAX_BUDGET", "TRADING_MAX_ENTRIES_STOCK_W3",
           "TRADING_BOLLINGER_GATE_W3", "TRADING_W3_STOP_PCT", "TRADING_W3_STOP_MINUTES",
           "TRADING_W3_TARGET_RETURN_PCT"),
    "w7": ("TRADING_BUCKET_STOCK_W7", "TRADING_W7_MAX_BUDGET", "TRADING_MAX_ENTRIES_STOCK_W7",
           "TRADING_BOLLINGER_GATE_W7", "TRADING_W7_STOP_PCT", "TRADING_W7_STOP_MINUTES",
           "TRADING_W7_TARGET_RETURN_PCT"),
}
_EXTRA: dict[str, tuple] = {   # key -> (book, order, label)
    "TRADING_BAND_TOUCH_SD": ("qqq", 41, "Bollinger band: width (SD)"),
    "TRADING_BAND_TOUCH_START": ("qqq", 42, "Entries start (ET)"),
    "TRADING_BAND_TOUCH_END": ("qqq", 43, "Entries end (ET)"),
    "TRADING_BAND_TOUCH_WIDTH": ("qqq", 44, "Spread width (morning)"),
    "TRADING_BAND_TOUCH_WIDTH_PM": ("qqq", 49, "Spread width (afternoon)"),
    "TRADING_BAND_TOUCH_PM_FROM": ("qqq", 76, "Afternoon width from"),
    "TRADING_VIX_LEVEL_MAX": ("qqq", 77, "VIX halt: ceiling"),
    "TRADING_BAND_TOUCH_ATM": ("qqq", 45, "Strike placement: at the money"),
    "TRADING_BAND_TOUCH_MACRO_GATE": ("qqq", 46, "Macro gate"),
    "TRADING_BAND_TOUCH_TREND_CHECK": ("qqq", 47, "Trend check"),
    "TRADING_BAND_TOUCH_MACD_CHECK": ("qqq", 48, "MACD check"),
    "TRADING_BAND_TOUCH_SLOPE_MODE": ("qqq", 136, "SMA slope turn entries"),
    "TRADING_BAND_TOUCH_SLOPE_SD": ("qqq", 137, "SMA slope turn: band width (SD)"),
    "TRADING_BAND_TOUCH_SLOPE_WAIT": ("qqq", 138, "SMA slope turn: wait after touch"),
    "TRADING_BAND_TOUCH_SLOPE_PERIOD": ("qqq", 139, "SMA slope turn: SMA period"),
    "TRADING_BAND_TOUCH_SLOPE_MAX_TRADES": ("live", 32, "Band touch: trades per day"),
    "TRADING_BAND_TOUCH_SLOPE_CONTRACTS": ("live", 31, "Band touch: contracts per trade"),
    "TRADING_BAND_TOUCH_MAX_HOLD_MINUTES": ("qqq", 142, "Band touch: time limit"),
    "TRADING_BAND_TOUCH_EMA_MODE": ("qqq", 78, "EMA9 slope entries"),
    "TRADING_BAND_TOUCH_EMA_BARS": ("qqq", 79, "EMA9 slope: window"),
    "TRADING_BAND_TOUCH_EMA_MIN": ("qqq", 80, "EMA9 slope: flat zone"),
    "TRADING_BAND_TOUCH_EMA_REGIME": ("qqq", 81, "EMA9/SMA20 regime"),
    "TRADING_BAND_TOUCH_EMA_GAP": ("qqq", 82, "EMA9/SMA20 regime: minimum gap"),
    "TRADING_BAND_TOUCH_SMA_SLOPE_BARS": ("qqq", 86, "EMA9/SMA20 regime: 20-SMA window"),
    "TRADING_BAND_TOUCH_CALLS_ON_FADE": ("qqq", 85, "EMA modes: calls on the band fade"),
    "TRADING_BAND_TOUCH_VWAP_SLOPE_BARS": ("qqq", 83, "VWAP slope confirmation: window"),
    "TRADING_BAND_TOUCH_VWAP_SLOPE_MIN": ("qqq", 84, "VWAP slope confirmation: size"),
    "TRADING_BAND_TOUCH_SD_HI": ("qqq", 74, "Fast-day band width (SD)"),
    "TRADING_BAND_TOUCH_VOL_PCT": ("qqq", 75, "Fast-day band: range trigger"),
    "TRADING_BAND_TOUCH_MIN_PROFIT_PCT": ("qqq", 71, "20-SMA exit: minimum profit"),
    "TRADING_ENGINE_PROFIT_LOCK_ARM_PCT": ("qqq", 72, "Profit lock: arms at"),
    "TRADING_ENGINE_PROFIT_LOCK_PCT": ("qqq", 73, "Profit lock: sell if back to"),
    "TRADING_ENGINE_EMA9_CUT": ("qqq", 87, "EMA9 cut exit"),
    "TRADING_ORB_LIVE": ("qqq", 90, "Live ORB (replaced, off)"),
    "TRADING_ORB_LIVE_MAX_DEBIT": ("qqq", 91, "Live model: max spread price"),
    "TRADING_ORB_LIVE_WIDTH": ("qqq", 93, "Live model: spread width"),
    "TRADING_ORB_LIVE_BACKSTOP_PCT": ("qqq", 92, "Live model: stop loss"),
    "TRADING_ORB_FILTER_B": ("qqq", 105, "Live ORB: quiet-day filter (B)"),
    "TRADING_ORB_EMA9_CUT": ("qqq", 106, "Live ORB: 9-EMA cut exit"),
    "TRADING_ORB_TREND_FILTER": ("qqq", 107, "Live ORB: trade with daily trend"),
    "TRADING_ORB_RANGE_MIN": ("qqq", 98, "ORB: opening range (minutes)"),
    "TRADING_ORB_ENTRY_END": ("qqq", 99, "ORB: signal window ends"),
    "TRADING_ORB_LIVE_LAST_ENTRY": ("qqq", 100, "Live model: last entry (ET)"),
    "TRADING_ORB_VWAP_SLOPE_BARS": ("qqq", 101, "ORB: VWAP slope gate"),
    "TRADING_ORB_VWAP_SLOPE_MIN": ("qqq", 102, "ORB: VWAP slope gate size"),
    "TRADING_ORB_ADDQ_BARS": ("qqq", 103, "ORB: ADDQ gate"),
    "TRADING_ORB_ADDQ_LEVEL": ("qqq", 108, "ORB: ADDQ above/below zero"),
    "TRADING_ORB_ADDQ_MIN": ("qqq", 104, "ORB: ADDQ gate size"),
    "TRADING_ORB_BREAK_BUFFER": ("qqq", 120, "ORB: breakout buffer"),
    "TRADING_ORB_REQUIRE_EMA9": ("qqq", 121, "ORB: require the 9-EMA"),
    "TRADING_ORB_VOLUME_MULT": ("qqq", 122, "ORB: breakout volume"),
    "TRADING_ORB_MAX_WIDTH_ATR": ("qqq", 123, "ORB: widest opening range"),
    "TRADING_ORB_TAKE_PROFIT_PCT": ("qqq", 124, "ORB: take profit"),
    "TRADING_ORB_BREAKEVEN_ARM_PCT": ("qqq", 125, "ORB: breakeven after"),
    "TRADING_ORB_TIME_STOP_MIN": ("qqq", 126, "ORB: time stop"),
    "TRADING_ORB_MIDPOINT_STOP": ("qqq", 127, "ORB: midpoint stop"),
    "TRADING_PULLBACK9_LIVE": ("live", 10, "Pullback: on"),
    "TRADING_PULLBACK9_MAX_TRADES": ("live", 12, "Pullback: trades per day"),
    "TRADING_PULLBACK9_BONUS_TRADES": ("qqq", 114, "Live model: extra trades after wins"),
    "TRADING_PULLBACK9_CONTRACTS": ("live", 11, "Pullback: contracts per trade"),
    "TRADING_PULLBACK9_TAKE_PROFIT_PCT": ("qqq", 111, "Live model: take profit"),
    "TRADING_PULLBACK9_BREAKEVEN_ARM_PCT": ("qqq", 112, "Live model: breakeven after"),
    "TRADING_WIN_TO_CONTINUE": ("live", 40, "All models: more trades only after a win"),
    "TRADING_SQUEEZE_CONTRACTS": ("live", 21, "Squeeze: contracts per trade"),
    "TRADING_SQUEEZE_ENTRY_EXTRA": ("qqq", 134, "Live squeeze: pay above the ask"),
    "TRADING_SQUEEZE_MAX_TRADES": ("live", 22, "Squeeze: trades per day"),
    "TRADING_SQUEEZE_LIVE": ("live", 20, "Squeeze: on"),
    "TRADING_SQUEEZE_RATCHET_ARM_PCT": ("qqq", 132, "Live squeeze: ratchet after"),
    "TRADING_SQUEEZE_RATCHET_GIVEBACK_PCT": ("qqq", 133, "Live squeeze: ratchet give-back"),
    "TRADING_PULLBACK9_RATCHET_ARM_PCT": ("qqq", 116, "Live model: ratchet after"),
    "TRADING_PULLBACK9_RATCHET_GIVEBACK_PCT": ("qqq", 117, "Live model: ratchet give-back"),
    "TRADING_SIDE_BY_SIDE": ("qqq", 115, "Live models: run side by side"),
    "TRADING_PDHL_LIVE": ("qqq", 94, "Live PDHL (prior-day high/low)"),
    "TRADING_PDHL_LIVE_MAX_DEBIT": ("qqq", 95, "Live PDHL: max spread price"),
    "TRADING_PDHL_LIVE_WIDTH": ("qqq", 97, "Live PDHL: spread width"),
    "TRADING_PDHL_LIVE_BACKSTOP_PCT": ("qqq", 96, "Live PDHL: backstop stop"),
    "TRADING_ENGINE_EMA9_CUT_MIN_PCT": ("qqq", 88, "EMA9 cut: minimum return"),
    "TRADING_ORPHAN_PROFIT_LOCK_ARM_PCT": ("s0", 72, "Profit lock: arms at"),
    "TRADING_ORPHAN_PROFIT_LOCK_PCT": ("s0", 73, "Profit books at (sells if back to)"),
    "TRADING_ORPHAN_STALL_MINUTES": ("s0", 74, "Stall: exit after (minutes)"),
    "TRADING_ORPHAN_STALL_ARM": ("s0", 75, "Stall: starts watching at"),
    "TRADING_WEEKLY_LIVE": ("global", 60, "Weekly CRWV live trading"),
    "TRADING_STOP_CONFIRM_TOTAL": ("global", 50, "Stop confirmation counts total minutes"),
    "TRADING_TREND_CHECK_DTE0": ("s0", 41, "Trend check"),
    "TRADING_TREND_BARS_DTE0": ("s0", 42, "Trend check: window"),
    "TRADING_TREND_MIN_PCT_DTE0": ("s0", 43, "Trend check: size"),
    "TRADING_TREND_CHECK_W3": ("w3", 41, "Trend check"),
    "TRADING_TREND_BARS_W3": ("w3", 42, "Trend check: window"),
    "TRADING_TREND_MIN_PCT_W3": ("w3", 43, "Trend check: size"),
    "TRADING_TREND_CHECK_W7": ("w7", 41, "Trend check"),
    "TRADING_TREND_BARS_W7": ("w7", 42, "Trend check: window"),
    "TRADING_TREND_MIN_PCT_W7": ("w7", 43, "Trend check: size"),
    "TRADING_MAX_TRADES_STOCK_0DTE": ("s0", 31, "Trades per run"),
    "TRADING_MAX_TRADES_STOCK_W3": ("w3", 31, "Trades per run"),
    "TRADING_MAX_TRADES_STOCK_W7": ("w7", 31, "Trades per run"),
    "TRADING_PULLBACK9_FREE_TRADES": ("live", 13, "Pullback: free trades"),
    "TRADING_SQUEEZE_FREE_TRADES": ("live", 23, "Squeeze: free trades"),
    "TRADING_BAND_TOUCH_FREE_TRADES": ("live", 33, "Band touch: free trades"),
    "TRADING_MID_ORDERS": ("global", 10, "Work orders from the mid"),
    "TRADING_ACCOUNT_FLOOR": ("global", 20, "Account floor"),
    "TRADING_MAX_DAILY_LOSS_PCT": ("global", 30, "Daily loss limit"),
    "TRADING_MAX_DAILY_LOSS_DOLLARS": ("global", 31, "Daily loss limit ($)"),
    "TRADING_DAILY_LOSS_FROM_PEAK": ("global", 32, "Daily loss limit: from the day's high"),
    "TRADING_ORPHAN_FORCE_CLOSE": ("global", 40, "Force close"),
}
_HELP: dict[str, str] = {
    "TRADING_BAND_TOUCH_PERIOD": (
        "The QQQ engine's only entry: live QQQ at/below the lower 1-minute band buys a call "
        "spread, at/above the upper band a put spread; it sells at the 20-SMA, the take profit "
        "or the stop. This is the number of 1-minute bars in the band's moving average."),
    "TRADING_ORPHAN_STOP_PCT": (
        "Sell a same-day stock spread when its return on cost falls to this. Also governs "
        "manual trades and weeklies on their expiry day."),
    "TRADING_ORPHAN_TARGET_RETURN_PCT": (
        "Sell a same-day stock spread once it is up this much. Also governs manual trades and "
        "weeklies on their expiry day. 0 = no target."),
    "TRADING_ORPHAN_FORCE_CLOSE": (
        "Every same-day position -- engine, stock books and manual -- is flattened at this "
        "time (ET), at the bid/ask."),
}


def _carded(registry: tuple) -> tuple:
    where: dict[str, tuple] = dict(_EXTRA)
    for book, keys in _CARDS.items():
        for i, k in enumerate(keys):
            where[k] = (book, (i + 1) * 10, _CORE[i])
    out = []
    for st in registry:
        if st.key in where:
            book, order, label = where[st.key]
            st = replace(st, book=book, order=order, label=label,
                         help=_HELP.get(st.key, st.help))
        out.append(st)
    return tuple(out)


REGISTRY = _carded(REGISTRY)
BY_KEY: dict[str, Setting] = {s.key: s for s in REGISTRY}

# The environment as the container started it, before overrides were applied.
# Captured on the first apply so "what would .env.production give me" stays
# answerable in a process whose os.environ has since been overwritten.
_BASE_ENV: Optional[dict[str, Optional[str]]] = None


def validate(key: str, raw: str) -> str:
    """Canonical string for `raw`, or ValueError saying why it is refused."""
    s = BY_KEY.get(key)
    if s is None:
        raise ValueError(f"{key} is not a tunable setting")
    v = str(raw).strip()
    if v == "" and s.allow_blank:
        return ""
    if s.kind == "bool":
        low = v.lower()
        if low in ("true", "1", "yes", "on"):
            return "true"
        if low in ("false", "0", "no", "off"):
            return "false"
        raise ValueError(f"{key}: expected true/false, got {raw!r}")
    if s.kind == "time":
        if not _TIME_RE.match(v):
            raise ValueError(f"{key}: expected HH:MM (24h, ET), got {raw!r}")
        return v
    try:
        num = int(v) if s.kind == "int" else float(v)
    except ValueError:
        raise ValueError(f"{key}: expected a number, got {raw!r}") from None
    if s.kind == "float" and num != num:  # NaN
        raise ValueError(f"{key}: NaN is not a setting")
    if s.min is not None and num < s.min:
        raise ValueError(f"{key}: {num} is below the minimum {s.min:g}")
    if s.max is not None and num > s.max:
        raise ValueError(f"{key}: {num} is above the maximum {s.max:g}")
    return str(num) if s.kind == "int" else f"{num:g}"


def read_file(path: Optional[str] = None) -> tuple[dict[str, str], list[str]]:
    """(valid overrides, problems). Unknown or invalid lines are skipped, never applied."""
    path = path or OVERRIDES_PATH
    out: dict[str, str] = {}
    problems: list[str] = []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return out, problems
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            problems.append(f"line {n}: no '=' -- ignored")
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        try:
            out[key] = validate(key, val)
        except ValueError as e:
            problems.append(f"line {n}: {e} -- ignored")
    return out, problems


def apply(path: Optional[str] = None) -> dict[str, str]:
    """Load the overrides into os.environ. Called from trading_engine/__init__."""
    global _BASE_ENV
    if _BASE_ENV is None:
        _BASE_ENV = {k: os.environ.get(k) for k in BY_KEY}
    overrides, problems = read_file(path)
    for p in problems:
        # print, not logging: this runs before any logging is configured and a
        # refused line must be visible in /var/log/qqq-trading.log.
        print(f"[trading_overrides] {p}")
    os.environ.update(overrides)
    return overrides


def base_value(key: str) -> Optional[str]:
    """What .env.production (the container env) sets, ignoring overrides."""
    if _BASE_ENV is not None:
        return _BASE_ENV.get(key)
    return os.environ.get(key)


_KEY_RE = re.compile(r"^TRADING_[A-Z0-9_]+$")


def _foreign_lines(path: str) -> list[str]:
    """TRADING_* lines this process's REGISTRY does not know, kept verbatim.

    Section 244. An API process started before a setting was added re-read the
    file through its own older whitelist and rewrote it without the new keys:
    2026-09-26 15:08 a UI save of the account floor deleted the four gate
    switches set from the CLI a minute earlier. Unknown keys are still never
    APPLIED by this process (read_file skips them); they are just not erased.
    """
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.readlines()
    except FileNotFoundError:
        return []
    out = []
    for line in raw:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.partition("=")[0].strip()
        if key not in BY_KEY and _KEY_RE.match(key):
            out.append(line)
    return out


def _write(overrides: dict[str, str], path: str) -> None:
    foreign = _foreign_lines(path)
    lines = [
        "# Trading overrides -- written by /trading/settings and scripts/settings.py.",
        "# Beats .env.production; picked up by the next cron cycle (no restart).",
        "# Only keys in trading_engine/settings_overrides.REGISTRY are honoured.",
    ]
    for s in REGISTRY:  # registry order keeps the file readable
        if s.key in overrides:
            lines.append(f"{s.key}={overrides[s.key]}")
    if foreign:
        lines.append("# kept: settings this process's code does not know (newer or retired)")
        lines.extend(foreign)
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".trading_overrides.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)  # atomic: a cycle never reads a half-written file


def _audit(who: str, changes: list[tuple[str, Optional[str], Optional[str]]]) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            for key, old, new in changes:
                f.write(f"{stamp}\t{who}\t{key}\t{old if old is not None else '(unset)'}"
                        f" -> {new if new is not None else '(unset)'}\n")
    except OSError:
        pass  # an unwritable audit log must not block a stop-loss change


def set_many(values: dict[str, object], who: str, path: Optional[str] = None) -> dict[str, str]:
    """Validate every value first, then write once. All or nothing."""
    path = path or OVERRIDES_PATH
    clean = {k: validate(k, str(v)) for k, v in values.items()}
    current, _ = read_file(path)
    changes = [(k, current.get(k), v) for k, v in clean.items() if current.get(k) != v]
    if changes:
        current.update(clean)
        _write(current, path)
        _audit(who, changes)
    return current


def unset(keys: list[str], who: str, path: Optional[str] = None) -> dict[str, str]:
    path = path or OVERRIDES_PATH
    for k in keys:
        if k not in BY_KEY:
            raise ValueError(f"{k} is not a tunable setting")
    current, _ = read_file(path)
    changes = [(k, current.pop(k), None) for k in keys if k in current]
    if changes:
        _write(current, path)
        _audit(who, changes)
    return current


def snapshot(path: Optional[str] = None) -> dict:
    """Every tunable with its default, .env.production value, override and effective value."""
    overrides, problems = read_file(path)
    rows = []
    for s in REGISTRY:
        base = base_value(s.key)
        ov = overrides.get(s.key)
        if ov is not None:
            effective, source = ov, "override"
        elif base is not None:
            effective, source = base, "env"
        else:
            effective, source = s.default, "default"
        rows.append({**asdict(s), "env_value": base, "override": ov,
                     "effective": effective, "source": source})
    return {"path": path or OVERRIDES_PATH, "settings": rows, "problems": problems}
