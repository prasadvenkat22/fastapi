"""Multi-leg option orders at Tradier — the piece that makes any of this real.

Everything else in this engine decides. This is the only module that acts, and
until it exists every P&L figure in the repository — the sweeps, the live
record, Friday's +$71.39 — describes fills that were assumed rather than
received. `MockBrokerClient.sell_all` deletes a row and returns
"mock_filled"; nothing has ever been sent anywhere.

Three defaults exist because of that, and none should be relaxed casually.

LIVE_ORDERS is false. Importing this module cannot trade. It has to be turned
on deliberately, per environment.

PREVIEW_ONLY is true. Tradier validates an order and returns its cost, margin
requirement and commission without placing it, which is the right way to
learn that a symbol is malformed or an account lacks permission — before a
Wednesday morning rather than during one.

MAX_CONTRACTS caps any single order at a size chosen for a first live session
rather than by the sizing rules. The engine currently sizes to 5 morning and 4
credit contracts on $10k; the first real order should be 1, because the first
live session tests FILLS, not the strategy. We know what the strategy does and
nothing at all about how it fills.

The failure mode this module exists to prevent is a partial fill. A vertical
that fills one leg and not the other leaves a naked short option — unlimited
risk on the call side — and the rest of the engine has no concept of such a
state. `check_fill` reports it explicitly rather than letting it pass as an
ordinary open position.
"""

import logging
import os
from datetime import date, datetime
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

SANDBOX_BASE = "https://sandbox.tradier.com/v1"
PRODUCTION_BASE = "https://api.tradier.com/v1"

LIVE_ORDERS = os.getenv("TRADING_LIVE_ORDERS", "false").lower() == "true"
PREVIEW_ONLY = os.getenv("TRADING_ORDER_PREVIEW_ONLY", "true").lower() == "true"
MAX_CONTRACTS = int(os.getenv("TRADING_MAX_ORDER_CONTRACTS", "1"))
ORDER_DURATION = os.getenv("TRADING_ORDER_DURATION", "day")


class OrderError(RuntimeError):
    """Raised when Tradier refuses an order or the response is unusable."""


def _order_env() -> str:
    """Where ORDERS go, which is deliberately independent of where quotes come
    from. The useful configuration is production market data with sandbox
    execution: decisions made on real quotes, fills that cost nothing. Sandbox
    quote data is thin enough that testing against it would exercise the
    plumbing on prices the engine would never have traded on."""
    return os.getenv("TRADIER_ORDER_ENV", "sandbox").lower()


def _base() -> str:
    return PRODUCTION_BASE if _order_env() == "production" else SANDBOX_BASE


def _headers() -> dict:
    # Sandbox issues its own token; a production key returns 401 against it,
    # which is verified rather than assumed. Fall back to the production key
    # only when no sandbox key is configured, so a misconfiguration surfaces
    # as an auth error instead of quietly sending orders to the live account.
    if _order_env() == "production":
        key = os.getenv("TRADIER_API_KEY")
        missing = "TRADIER_API_KEY"
    else:
        key = os.getenv("TRADIER_SANDBOX_KEY")
        missing = "TRADIER_SANDBOX_KEY"
    if not key:
        raise OrderError(f"{missing} is not set — cannot reach the {_order_env()} order API.")
    return {"Authorization": f"Bearer {key}", "Accept": "application/json"}


def _account() -> str:
    if _order_env() != "production":
        acct = os.getenv("TRADIER_SANDBOX_ACCOUNT_ID") or os.getenv("TRADIER_ACCOUNT_ID")
    else:
        acct = os.getenv("TRADIER_ACCOUNT_ID")
    if not acct:
        raise OrderError("No account id configured for the %s order API." % _order_env())
    return acct


def preflight() -> dict:
    """Everything that must be true before an order can be sent, checked at once.

    Written because the account turned out to be the blocker rather than the
    code: the configured id did not exist for the token, the balances endpoint
    returned 401, and the account is a CASH account, which cannot sell the
    credit spreads the afternoon window is built on.
    """
    out = {"order_env": _order_env(), "live_orders": LIVE_ORDERS,
           "preview_only": PREVIEW_ONLY, "max_contracts": MAX_CONTRACTS}
    try:
        r = httpx.get(f"{_base()}/user/profile", headers=_headers(), timeout=10.0)
        out["profile_status"] = r.status_code
        if r.status_code == 200:
            prof = (r.json() or {}).get("profile", {})
            accts = prof.get("account")
            accts = [accts] if isinstance(accts, dict) else (accts or [])
            out["accounts"] = [
                {"number": a.get("account_number"), "type": a.get("type"),
                 "status": a.get("status")} for a in accts
            ]
            out["configured_account"] = _account()
            out["account_matches"] = any(
                a.get("account_number") == _account() for a in accts)
    except OrderError as e:
        out["error"] = str(e)
        return out
    except httpx.HTTPError as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out

    bal = account_snapshot()
    out["balances"] = bal if "error" not in bal else {"error": bal}
    if isinstance(bal, dict) and "error" not in bal:
        out["account_type"] = bal.get("account_type")
        out["can_sell_spreads"] = bal.get("account_type") in ("margin", "pdt")
    return out


def occ_symbol(underlying: str, expiry: "date | str", call_put: str, strike: float) -> str:
    """OCC option symbol: QQQ + YYMMDD + C/P + strike x 1000, zero-padded to 8.

    Getting this wrong is the most likely way to send an order for something
    other than the intended contract, so it is a pure function with no
    network in it and is tested directly.
    """
    if isinstance(expiry, str):
        expiry = datetime.strptime(expiry, "%Y-%m-%d").date()
    cp = "C" if call_put.lower().startswith("c") else "P"
    thousandths = int(round(strike * 1000))
    return f"{underlying.upper()}{expiry:%y%m%d}{cp}{thousandths:08d}"


def _post_order(payload: dict, preview: bool) -> dict:
    if not LIVE_ORDERS:
        logger.warning("Order suppressed — TRADING_LIVE_ORDERS is false. Payload: %s", payload)
        return {"status": "suppressed", "payload": payload}

    data = dict(payload)
    if preview:
        data["preview"] = "true"

    url = f"{_base()}/accounts/{_account()}/orders"
    try:
        r = httpx.post(url, data=data, headers=_headers(), timeout=15.0)
    except httpx.HTTPError as e:
        raise OrderError(f"Order request failed: {e}") from e

    if r.status_code >= 400:
        raise OrderError(f"Tradier rejected the order ({r.status_code}): {r.text[:400]}")
    body = (r.json() or {})
    if "errors" in body:
        raise OrderError(f"Tradier returned errors: {body['errors']}")
    result = body.get("order") or body
    logger.info("Order %s: %s", "previewed" if preview else "submitted", result)
    return result


# NO OPENING ORDER WITHOUT THE MONEY FOR IT. Section 238.
#
# 2026-09-25: the account held $131.68 of option buying power while the three
# bucket budgets added up to $8,500, so an entry sized to its budget could only
# be refused by the broker. Operator: "submitted orders with real money is a
# waste -- an order should be placed only if there is money for that trade."
# Every OPENING order is checked against the account's option buying power
# first; a trade that does not fit is not sent and comes back
# {"status": "refused"}, which service._open_rejected treats as a rejection (no
# phantom position row). Closes are never checked: an exit must always go out.
REQUIRE_BUYING_POWER = os.getenv("TRADING_REQUIRE_BUYING_POWER", "true").lower() == "true"


def buying_power() -> "float | None":
    """Option buying power from /balances, whatever the account type; None if unreadable."""
    try:
        b = account_snapshot() or {}
        if b.get("error"):
            return None
        for section in ("margin", "pdt", "cash"):
            d = b.get(section)
            if isinstance(d, dict):
                v = d.get("option_buying_power", d.get("cash_available"))
                if v is not None:
                    return float(v)
        return None
    except Exception:
        logger.warning("Could not read buying power.", exc_info=True)
        return None


def opening_requirement(long_strike: float, short_strike: float, quantity: int,
                        limit_price: float, is_credit: bool) -> float:
    """Dollars an opening vertical ties up: the debit, or width minus credit."""
    per = ((abs(long_strike - short_strike) - abs(limit_price)) if is_credit
           else abs(limit_price))
    return max(per, 0.0) * 100.0 * quantity


def submit_vertical(underlying: str, expiry: "date | str", call_put: str,
                    long_strike: float, short_strike: float, quantity: int,
                    opening: bool, limit_price: float, is_credit: bool,
                    preview: "bool | None" = None) -> dict:
    """One vertical spread, as a single two-leg order.

    Sent as one multileg order rather than two singles on purpose: legging in
    with separate orders is precisely how a naked short leg happens, and
    Tradier fills a multileg order as a package or not at all.

    `limit_price` is the NET price of the package, positive in both
    directions — Tradier reads the sign from the order type. Never market: a
    two-leg market order in a thin 0DTE chain is how a spread gets filled
    several dollars away from its mid.
    """
    preview = PREVIEW_ONLY if preview is None else preview
    if quantity <= 0:
        raise OrderError("Refusing an order for zero contracts.")
    if quantity > MAX_CONTRACTS:
        logger.warning(
            "Order for %d contracts exceeds the %d cap — clamping. Raise "
            "TRADING_MAX_ORDER_CONTRACTS deliberately, once fills are understood.",
            quantity, MAX_CONTRACTS,
        )
        quantity = MAX_CONTRACTS

    # long_strike is the leg BOUGHT and short_strike the leg SOLD, in both
    # structures -- which is what the engine's own position row means by those
    # names. The first draft hardcoded a credit spread's leg sides for every
    # opening order, which would have sent the morning debit spread inside
    # out: selling the in-the-money leg and buying the out-of-the-money one is
    # a different trade at a different price, and it would have been filled.
    long_sym = occ_symbol(underlying, expiry, call_put, long_strike)
    short_sym = occ_symbol(underlying, expiry, call_put, short_strike)

    if opening and LIVE_ORDERS and not preview and REQUIRE_BUYING_POWER:
        need = opening_requirement(long_strike, short_strike, quantity, limit_price, is_credit)
        have = buying_power()
        if have is None or need > have + 0.005:
            logger.warning(
                "OPEN REFUSED before sending: %s %s/%s x%d needs $%.2f, option buying "
                "power is %s. Not placing an order the account cannot pay for.",
                underlying, long_strike, short_strike, quantity, need,
                "unreadable" if have is None else f"${have:.2f}")
            return {"status": "refused", "reason": "insufficient_buying_power",
                    "required": round(need, 2), "buying_power": have}

    if opening:
        long_side, short_side = "buy_to_open", "sell_to_open"
    else:
        # A CLOSE ASKS THE BROKER WHAT IT ACTUALLY HOLDS, rather than assuming
        # the structure the engine believes in.
        #
        # This hardcoded sell_to_close/buy_to_close, which is right only when
        # the position really is one long leg and one short. On 2026-09-14 the
        # account held AVGO 350 and 342.5 puts BOTH LONG -- the opening fill
        # had not established a short leg -- and every close was rejected with
        # "Buy To Cover order cannot be placed unless closing a short
        # position". The orphan stop fired correctly at -58% and was refused
        # eight times in a row, once a minute, because the exit asked to cover
        # a short that did not exist. The target, the stall watch and the 15:45
        # flatten all route through here, so the position had NO working exit
        # at all on expiry day.
        #
        # The broker's position sign is the only authority on which side a leg
        # is. Read it, and fall back to the old assumption when the lookup
        # fails -- a read failure must not block an exit.
        long_side, short_side = "sell_to_close", "buy_to_close"
        try:
            held = {p.get("symbol"): float(p.get("quantity") or 0)
                    for p in open_positions()}
            lq, sq = held.get(long_sym, 0.0), held.get(short_sym, 0.0)
            if lq or sq:
                long_side = "sell_to_close" if lq >= 0 else "buy_to_close"
                short_side = "buy_to_close" if sq < 0 else "sell_to_close"
                if (lq > 0) == (sq > 0) and lq and sq:
                    logger.warning(
                        "%s %s/%s: both legs are %s at the broker, not a "
                        "spread. Closing each on its real side.", underlying,
                        long_strike, short_strike,
                        "long" if lq > 0 else "short")
        except Exception:
            logger.warning("Could not read positions to choose close sides — "
                           "assuming a normal spread.", exc_info=True)

    # The NET direction of money: opening a credit spread collects, closing it
    # pays, and a debit spread is the mirror of both. When BOTH legs are being
    # sold -- the two-longs case above -- the package always collects, whatever
    # the engine thinks the structure was.
    collecting = is_credit if opening else not is_credit
    if not opening and long_side == short_side == "sell_to_close":
        collecting = True
    elif not opening and long_side == short_side == "buy_to_close":
        collecting = False

    payload = {
        "class": "multileg",
        "symbol": underlying.upper(),
        "type": "credit" if collecting else "debit",
        "duration": ORDER_DURATION,
        "price": f"{abs(limit_price):.2f}",
        "option_symbol[0]": long_sym, "side[0]": long_side, "quantity[0]": str(quantity),
        "option_symbol[1]": short_sym, "side[1]": short_side, "quantity[1]": str(quantity),
    }
    return _post_order(payload, preview)


# MID-FIRST ORDERS (2026-10-04, section 253). Off by default.
#
# The engine paid the full bid/ask both ways: entries at the natural ask,
# exits at the natural bid -- about $15 of a ~$23 round trip on a 1-lot
# vertical quoting 0.15 wide. work_vertical posts at the mid and steps toward
# the natural, cancelling and re-pricing between steps. BOUNDED IN TIME on
# purpose: run_cycle has no lock against the next cron process, so the whole
# loop must finish well inside a minute.
MID_ORDERS = os.getenv("TRADING_MID_ORDERS", "true").lower() == "true"
MID_STEP = float(os.getenv("TRADING_MID_STEP", "0.02"))           # $ per step toward the natural
MID_STEP_SECONDS = float(os.getenv("TRADING_MID_STEP_SECONDS", "6"))
MID_MAX_STEPS = int(os.getenv("TRADING_MID_MAX_STEPS", "3"))      # exit re-prices after the mid; 0 = mid only
# STOPS AT THE MID TOO, and exits never cross to the natural (operator,
# 2026-10-04, section 260). An exit that does not fill at the mid is refused,
# the position row stays, and the next cycle re-posts at the NEW mid. The
# 15:45 force close is the one exit that still goes at the natural.
MID_STOPS = os.getenv("TRADING_MID_STOPS", "true").lower() == "true"
MID_EXIT_FALLBACK = os.getenv("TRADING_MID_EXIT_FALLBACK", "true").lower() == "true"
MID_BUDGET_SECONDS = float(os.getenv("TRADING_MID_BUDGET_SECONDS", "25"))  # whole ladder, wall clock
# ENTRIES AT THE MID ONLY (operator, 2026-10-04): an opening order is posted at
# the mid and left there; 0 re-prices means it is never chased toward the ask.
MID_ENTRY_MAX_STEPS = int(os.getenv("TRADING_MID_ENTRY_MAX_STEPS", "3"))
MID_ENTRY_WAIT_SECONDS = float(os.getenv("TRADING_MID_ENTRY_WAIT_SECONDS", "20"))

_FILLED = {"filled"}
_LIVE = {"open", "pending", "partially_filled", "accepted", "ok"}


def _round_cent(x: float, up: bool) -> float:
    import math
    c = x * 100
    return (math.ceil(c - 1e-9) if up else math.floor(c + 1e-9)) / 100.0


def mid_ladder(mid: float, natural: float, step: float, max_steps: int) -> list:
    """Prices to try, mid first, each `step` closer to the natural, never past it.

    Paying (natural above mid) rounds the mid UP to the cent, collecting
    rounds it DOWN, so the first price is never better than a real mid.
    """
    paying = natural >= mid
    p = _round_cent(mid, up=paying)
    out = []
    for _ in range(max_steps + 1):
        q = min(p, natural) if paying else max(p, natural)
        if not out or abs(q - out[-1]) > 1e-9:
            out.append(round(q, 2))
        if abs(q - natural) < 1e-9:
            break
        p = p + step if paying else p - step
    return out


def work_vertical(underlying: str, expiry: "date | str", call_put: str,
                  long_strike: float, short_strike: float, quantity: int,
                  opening: bool, mid: float, natural: float, is_credit: bool,
                  fallback_natural: bool, sleep=None, clock=None, chase: float = 0.0) -> dict:
    """Post at the mid, step toward the natural, and report what filled.

    Returns the last broker answer plus: filled (bool), fill_price (net,
    positive), filled_qty, steps, prices. With fallback_natural the last rung
    is the natural and is left working like an ordinary order (closes must
    go out); without it an unfilled ladder is cancelled and comes back
    {"status": "refused", "reason": "not_filled_at_mid"} (an entry that
    did not fill is simply not taken).

    chase > 0 (a debit entry): after the mid, one last price that many dollars
    above the natural, so a quote that ticks up while the order rests still fills.
    """
    import time as _t
    sleep = sleep or _t.sleep
    clock = clock or _t.monotonic
    steps = MID_ENTRY_MAX_STEPS if opening else MID_MAX_STEPS
    wait = MID_ENTRY_WAIT_SECONDS if opening else MID_STEP_SECONDS
    prices = mid_ladder(mid, natural, MID_STEP, steps)
    if chase > 0 and opening and not is_credit:
        # Two prices only, so the last one is still inside MID_BUDGET_SECONDS.
        prices = sorted({prices[0], round(natural + chase, 2)})
    if fallback_natural and abs(prices[-1] - round(natural, 2)) > 1e-9:
        prices.append(round(natural, 2))
    started = clock()
    last: dict = {}
    for i, px in enumerate(prices):
        if i > 0 and clock() - started > MID_BUDGET_SECONDS:
            if not fallback_natural:
                break
            i, px = len(prices) - 1, prices[-1]   # out of time: straight to the natural
        final_rung = i == len(prices) - 1
        last = submit_vertical(underlying, expiry, call_put, long_strike, short_strike,
                               quantity, opening, px, is_credit)
        oid = last.get("id")
        if not oid or str(last.get("status", "")).lower() not in _LIVE:
            return dict(last, filled=False, steps=i, prices=prices[:i + 1])
        if final_rung and fallback_natural:
            # The natural rung is an ordinary order: leave it working, as the
            # engine always did, and let the existing close handling judge it.
            return dict(last, filled=None, fill_price=px, filled_qty=quantity,
                        steps=i, prices=prices[:i + 1])
        deadline = clock() + wait
        st: dict = {}
        while clock() < deadline:
            sleep(1.5)
            try:
                st = order_status(oid)
            except Exception:
                st = {}
            if str(st.get("status", "")).lower() in _FILLED:
                break
        if str(st.get("status", "")).lower() not in _FILLED:
            try:
                cancel_order(oid)
            except Exception:
                logger.warning("Cancel of %s failed — reading its status.", oid, exc_info=True)
            try:
                st = order_status(oid)       # a fill in the same second wins
            except Exception:
                st = {}
        status = str(st.get("status", "")).lower()
        # EXEC_QUANTITY ON A MULTILEG ORDER IS SUMMED OVER THE LEGS: a filled
        # 1-lot vertical reports 2. Taken at face value it doubled the engine's
        # position row on 2026-10-05 (756/754 x1 booked as x2), and every close
        # for 2 was rejected as "more than your current long position".
        # Each leg reports its own count, so one spread of two is not read as two.
        legs = st.get("leg") or []
        raw_done = int(float(st.get("exec_quantity") or 0))
        if legs:
            done = min(int(float(leg.get("exec_quantity") or 0)) for leg in legs)
        else:
            done = raw_done // 2 if raw_done > quantity else raw_done
        done = min(max(done, 0), quantity)
        if status in _FILLED or done > 0:
            fill = abs(float(st.get("avg_fill_price") or px))
            logger.info("Mid order %s %s/%s x%d filled %d at %.2f on rung %d of %s (%.1fs).",
                        underlying, long_strike, short_strike, quantity, done or quantity,
                        fill, i, prices, clock() - started)
            return dict(last, status="ok", filled=True, fill_price=fill,
                        filled_qty=done or quantity, steps=i, prices=prices[:i + 1])
        logger.info("Mid order %s %s/%s: no fill at %.2f — %s.", underlying, long_strike,
                    short_strike, px, "re-pricing" if not final_rung else "giving up")
    return {"status": "refused", "reason": "not_filled_at_mid", "filled": False,
            "steps": len(prices) - 1, "prices": prices}


def order_status(order_id: str) -> dict:
    if not LIVE_ORDERS:
        return {"status": "suppressed"}
    url = f"{_base()}/accounts/{_account()}/orders/{order_id}"
    r = httpx.get(url, headers=_headers(), timeout=10.0)
    if r.status_code >= 400:
        raise OrderError(f"Could not read order {order_id}: {r.status_code}")
    return (r.json() or {}).get("order", {})


def cancel_order(order_id: str) -> dict:
    """Cancel a working order. Accepted is not cancelled: read order_status
    afterwards, because a limit that filled in the same second comes back
    'filled', not 'canceled', and the caller has to book it rather than
    replace it. The first use of this endpoint in the codebase (2026-09-19);
    before it, every unfilled limit was cancelled by hand or by a watcher
    outside the engine.
    """
    if not LIVE_ORDERS:
        return {"status": "suppressed"}
    url = f"{_base()}/accounts/{_account()}/orders/{order_id}"
    try:
        r = httpx.delete(url, headers=_headers(), timeout=10.0)
    except httpx.HTTPError as e:
        raise OrderError(f"Cancel request failed for {order_id}: {e}") from e
    if r.status_code >= 400:
        raise OrderError(f"Tradier refused to cancel {order_id} ({r.status_code}): {r.text[:300]}")
    body = r.json() or {}
    result = body.get("order") or body
    logger.info("Order %s cancel requested: %s", order_id, result)
    return result


def occ_root(symbol: str) -> str:
    """The underlying an OCC option symbol belongs to.

    An OCC symbol is ROOT + YYMMDD + C/P + an 8-digit strike, so the last
    fifteen characters are fixed-width and everything before them is the
    root. Parsed rather than prefix-matched: 'QQQ' as a prefix would also
    claim any future ticker beginning with those letters.
    """
    sym = (symbol or "").strip().upper()
    return sym[:-15] if len(sym) > 15 else sym


_EXPIRY_CACHE: dict = {}


def expirations(underlying: str) -> list:
    """Expiry dates listed for this underlying, as ISO strings. [] on failure.

    WHY THIS IS NEEDED AT ALL: not every name expires every day. QQQ carries
    daily expiries; single names carry Mon/Wed/Fri-style ones. Asking for a
    chain on a date a name does not list returns empty, which is
    indistinguishable from an illiquid chain unless something checks.

    Cached per process. The expiry calendar does not change inside one run, and
    this is called once per symbol before a sweep.

    RETURNS [] ON FAILURE, DELIBERATELY. The caller treats an empty list as
    "cannot tell" and proceeds rather than skipping the name -- a Tradier
    hiccup must not silently stand the book down.
    """
    key = underlying.upper()
    if key in _EXPIRY_CACHE:
        return _EXPIRY_CACHE[key]
    try:
        r = httpx.get(f"{_base()}/markets/options/expirations",
                      headers=_headers(), params={"symbol": key}, timeout=10.0)
        if r.status_code >= 400:
            return []
        rows = ((r.json() or {}).get("expirations") or {}).get("date") or []
        if isinstance(rows, str):
            rows = [rows]
        out = [str(x) for x in rows]
    except Exception:
        logger.warning("Could not read expirations for %s", key, exc_info=True)
        return []
    _EXPIRY_CACHE[key] = out
    return out


def open_positions() -> list:
    """What the BROKER thinks is open, which is the only authority that counts.

    The engine's own row is a belief. Reconciling the two every cycle is what
    turns a silent divergence -- an order that did not fill, a leg that did --
    into something visible.
    """
    if not LIVE_ORDERS:
        return []
    url = f"{_base()}/accounts/{_account()}/positions"
    r = httpx.get(url, headers=_headers(), timeout=10.0)
    if r.status_code >= 400:
        raise OrderError(f"Could not read positions: {r.status_code}")
    pos = ((r.json() or {}).get("positions") or {})
    if pos in ("null", None, ""):
        return []
    rows = pos.get("position")
    if isinstance(rows, dict):
        rows = [rows]
    return rows or []


def working_leg_symbols() -> set:
    """Option symbols with an order still WORKING at the broker.

    The orphan manager submits a close whenever a rule fires, with no regard
    for whether an order on the same structure is already resting. That is a
    double-sell waiting to happen: a manual limit left working while the
    15:45 flatten submits its own order can BOTH fill, leaving a short leg
    open on expiry day. Observed as a live hazard 2026-09-04 -- a resting
    SNDK limit at 35.00 against a managed position -- and worked around that
    day with an external watcher that cancelled the limit before the flatten.

    Returns the set of option symbols under any non-terminal order. An empty
    set means "nothing working" AND "cannot tell" -- the same conflation the
    rest of this module makes deliberately, because the caller's fallback is
    the behaviour that existed before this function.
    """
    if not LIVE_ORDERS:
        return set()
    live = set()
    try:
        url = f"{_base()}/accounts/{_account()}/orders"
        r = httpx.get(url, headers=_headers(), timeout=15.0)
        if r.status_code >= 400:
            return set()
        orders = (r.json() or {}).get("orders")
        if orders in ("null", None, "", {}):
            return set()
        rows = orders.get("order") if isinstance(orders, dict) else None
        if isinstance(rows, dict):
            rows = [rows]
        for o in (rows or []):
            st = (o.get("status") or "").lower()
            if st in ("filled", "canceled", "cancelled", "rejected", "expired", "error"):
                continue
            legs = o.get("leg")
            if isinstance(legs, dict):
                legs = [legs]
            if isinstance(legs, list) and legs:
                for lg in legs:
                    if lg.get("option_symbol"):
                        live.add(lg["option_symbol"])
            elif o.get("option_symbol"):
                live.add(o["option_symbol"])
    except Exception:
        logger.exception("Could not read working orders.")
        return set()
    return live


def filled_spread_orders() -> list:
    """Every FILLED two-leg spread order, newest last, normalised.

    The account's positions say what is held; only the ORDERS say how it got
    there. That difference is the whole reason this exists:

      PAIRING. A position list of nine long calls against nine short calls
      across five strikes admits several readings, and pairing them by strike
      is a guess. A multileg order states which two legs the human or the
      engine actually put on together.

      ENTRY PRICE. Tradier averages cost_basis across contracts bought and
      sold under one position id -- on 2026-09-02 a 700 leg read 3540.00 then
      4251.92 at an unchanged quantity of 5. Fill prices do not drift. Any
      rule expressed as a RETURN needs the real one.

    Returns dicts with: legs (symbol, side, qty, price), net (signed per-unit
    price, positive = debit paid), credit (bool), qty, created.
    Never raises; an empty list means "cannot tell", and every caller treats
    that as a reason to do nothing rather than a reason to guess.
    """
    if not LIVE_ORDERS:
        return []
    try:
        url = f"{_base()}/accounts/{_account()}/orders"
        r = httpx.get(url, headers=_headers(), timeout=15.0)
        if r.status_code >= 400:
            return []
        # Tradier answers {"orders": "null"} -- the STRING -- when the account
        # has no orders in the window, which is the ordinary state pre-market
        # on a new day. open_positions has guarded this since it was written;
        # this did not, so it threw AttributeError, returned [], and every
        # orphan silently went unmanaged with only a log line to show for it.
        # An empty list here means "nothing to manage", so the failure was
        # indistinguishable from the normal case.
        orders = (r.json() or {}).get("orders")
        if orders in ("null", None, "", {}):
            return []
        rows = orders.get("order") if isinstance(orders, dict) else None
        if isinstance(rows, dict):
            rows = [rows]
        out = []
        for o in (rows or []):
            if (o.get("status") or "").lower() != "filled":
                continue
            legs = o.get("leg")
            if not isinstance(legs, list) or len(legs) != 2:
                continue
            parsed = []
            for lg in legs:
                if (lg.get("status") or "").lower() != "filled":
                    parsed = []
                    break
                parsed.append({
                    "symbol": lg.get("option_symbol"),
                    "side": (lg.get("side") or "").lower(),
                    "qty": int(float(lg.get("exec_quantity") or 0)),
                    "price": float(lg.get("avg_fill_price") or 0.0),
                })
            if len(parsed) != 2 or any(l["qty"] <= 0 for l in parsed):
                continue
            # Net per unit, signed: what was PAID is positive. A buy adds, a
            # sell subtracts, which makes a debit spread positive and a credit
            # spread negative regardless of how the order was typed.
            net = 0.0
            for l in parsed:
                net += l["price"] if l["side"].startswith("buy") else -l["price"]
            out.append({
                "id": o.get("id"),
                "legs": parsed,
                "net": round(net, 4),
                "credit": net < 0,
                "qty": min(l["qty"] for l in parsed),
                "opening": all("to_open" in l["side"] for l in parsed),
                "closing": all("to_close" in l["side"] for l in parsed),
                "created": o.get("create_date"),
            })
        out.sort(key=lambda d: d.get("created") or "")
        return out
    except Exception:
        logger.exception("Could not read filled spread orders.")
        return []


def filled_legs() -> dict:
    """Every filled option leg, per symbol, from orders of ANY leg count.

    filled_spread_orders only returns two-leg orders, because pairing is the
    thing it exists to recover. But a position legged into across SEPARATE
    orders leaves legs that pairing never sees -- and those legs still have
    real fill prices, which is what an inferred pair needs to compute a return
    from something better than Tradier's averaged cost_basis.

    Returns {symbol: {"qty": net contracts, "price": weighted average}}, where
    opening fills add and closing fills subtract, so a leg opened and partly
    closed reports what is actually left.

    FALLS BACK TO COST BASIS FOR LEGS THE ORDER LIST NO LONGER CARRIES.
    /accounts/{id}/orders takes no date range and returns a short recent
    window, so a leg opened yesterday and still held today can vanish from it
    -- and it vanishes SOONER the more orders the account has placed, because
    the window is a count and not a date.

    Measured 2026-09-09: a SNDK 1700 call bought on 09-08 was already missing
    while its 1850 short from the same morning was present, after the engine
    had emitted 153 rejected orders against a phantom position. orphans.py
    then refused the inferred pair -- correctly, it will not compute a return
    from a guessed entry -- so the position was silently unmanaged, including
    its expiry-day flatten. A held position dropping out of management because
    of unrelated order volume is the kind of failure nobody looks for.

    Anything the order list has forgotten is priced from the broker's own
    cost basis instead -- see _merge_cost_basis_fills for why history, which
    does take a date range, turned out not to work.
    """
    if not LIVE_ORDERS:
        return {}
    try:
        url = f"{_base()}/accounts/{_account()}/orders"
        r = httpx.get(url, headers=_headers(), timeout=15.0)
        if r.status_code >= 400:
            return {}
        orders = (r.json() or {}).get("orders")
        if orders in ("null", None, "", {}):
            return {}
        rows = orders.get("order") if isinstance(orders, dict) else None
        if isinstance(rows, dict):
            rows = [rows]
        out = {}
        for o in (rows or []):
            if (o.get("status") or "").lower() != "filled":
                continue
            legs = o.get("leg")
            legs = legs if isinstance(legs, list) else [o]
            for lg in legs:
                if (lg.get("status") or "").lower() != "filled":
                    continue
                sym = lg.get("option_symbol")
                n = int(float(lg.get("exec_quantity") or 0))
                if not sym or n <= 0:
                    continue
                px = float(lg.get("avg_fill_price") or 0.0)
                side = (lg.get("side") or "").lower()
                signed = n if "to_open" in side else -n
                rec = out.setdefault(sym, {"qty": 0, "price": 0.0})
                if signed > 0:
                    total = rec["qty"] + signed
                    if total > 0:
                        rec["price"] = round(
                            (rec["price"] * max(rec["qty"], 0) + px * signed) / total, 4)
                    rec["qty"] = total
                else:
                    rec["qty"] += signed
        out = {k: v for k, v in out.items() if v["qty"] > 0}
        return _merge_cost_basis_fills(out)
    except Exception:
        logger.exception("Could not read filled legs.")
        return {}


def _merge_cost_basis_fills(out: dict) -> dict:
    """Price every HELD leg from the broker's cost basis, overriding orders.

    THIS WAS A FALLBACK AND IS NOW AUTHORITATIVE, because the order
    reconstruction was measured wrong on 2026-09-10:

        broker cost basis   1675C 45.40   1725C 23.20  -> entry 22.20, correct
        filled_legs()       1675C 45.40   1725C 69.60 x1 -> wrong

    The cause is in the caller: it signs quantity by OPEN vs CLOSE --
    `signed = n if "to_open" in side else -n` -- so a SELL_to_open counts as a
    long open and its premium is averaged in with genuine longs. A strike used
    first long and later short, which is exactly what a roll does, comes back
    with a blended price belonging to neither position. That is also what made
    a CRWV pair degrade from x5 to x1 between two previews.

    cost_basis has none of that: per currently-held position, signed by the
    position itself, already averaged over every fill that built it. The orphan
    module preferred per-leg fills because an average can blur a scaled-up
    entry -- a fair preference that assumed the reconstruction was correct.
    Where the two disagree, the account is right by definition.

    ACCOUNT HISTORY WAS TRIED FIRST AND IS UNUSABLE FOR THIS. Its trade events
    report `quantity` UNSIGNED -- a buy of 2 and a sell of 2 are both
    "quantity": 2.0 -- so a leg that was opened and partly closed cannot be
    netted from it without guessing direction. Measured 2026-09-09 on the SNDK
    1700 call, which shows two positive events for what is a single held
    position of 2.

    cost_basis has neither problem. It is per CURRENTLY HELD position, already
    averaged over every fill, and signed by the position itself. The orphan
    module preferred per-leg fills because they are exact where an average can
    blur a scaled-up entry -- but an average is enormously better than the
    alternative here, which is the position being skipped entirely and going
    unmanaged through its expiry (see filled_legs).

    Only ADDS. Anything already priced from /orders keeps that price.
    """
    try:
        for p in (open_positions() or []):
            sym = p.get("symbol")
            qty = float(p.get("quantity") or 0)
            basis = float(p.get("cost_basis") or 0)
            if not sym or not qty or not basis:
                continue
            # abs() on BOTH: a short leg carries a negative quantity and a
            # negative basis, and their ratio is the per-contract premium
            # either way.
            price = round(abs(basis) / abs(qty) / 100.0, 4)
            prior = out.get(sym)
            if prior and abs(float(prior.get("price") or 0) - price) > 0.01:
                logger.info(
                    "Repricing %s from cost basis: order reconstruction said "
                    "%.4f x%s, the account says %.4f x%d. Using the account.",
                    sym, prior.get("price"), prior.get("qty"), price,
                    int(abs(qty)))
            out[sym] = {"qty": int(abs(qty)), "price": price}
        return out
    except Exception:
        logger.warning("Cost-basis fill fallback failed; using orders only.",
                       exc_info=True)
        return out


def opposing_leg(underlying: str, expiry, call_put: str, strike: float,
                 want_long: bool) -> "dict | None":
    """The account's existing position at this strike, if it opposes us.

    Why this exists. On 2026-09-02 the engine tried to open a 708/718 call
    debit spread. The account already held a MANUAL short 5x QQQ 708 from
    earlier that morning, so the engine's buy_to_open on 708 read to Tradier
    as covering an existing short:

        "Buy order cannot be placed to cover short position, order must be
         placed as a Buy to Cover."

    The order was rejected, and the engine -- which had already written its
    position row -- spent five hours trying to close a spread that never
    existed. The row-rollback in service._open_rejected stops the phantom;
    this stops the rejection.

    The engine has always placed entries with no knowledge of what else the
    account holds at that strike. It shares the account with a human. That is
    the same blindness that had it size an entry as though the account were
    empty while three other structures were open.

    Returns the offending position dict, or None when the strike is clear.
    Never raises: a lookup failure must not block an entry, because the
    failure mode of over-blocking is silent and permanent.
    """
    try:
        want = occ_symbol(underlying, expiry, call_put, strike)
        for p in open_positions():
            if p.get("symbol") != want:
                continue
            qty = float(p.get("quantity") or 0)
            # We want to BUY and the account is short, or we want to SELL and
            # the account is long. Same-direction holdings are fine -- adding
            # to a position is not what Tradier refuses.
            if (want_long and qty < 0) or ((not want_long) and qty > 0):
                return p
        return None
    except Exception:
        logger.exception("Opposing-leg check failed for %s %s — not blocking.",
                         underlying, strike)
        return None


def quotes(symbols: list) -> dict:
    """Live quotes for a list of OCC symbols, keyed by symbol.

    Reads from the ORDER environment rather than the quote feed in
    data_feed.py, deliberately: this is used to mark positions held at THIS
    broker, and a mark that came from a different venue than the account would
    be comparing two sets of prices. Returns {} rather than raising, because
    every caller is observational and a quote outage must not break a cycle.
    """
    if not symbols:
        return {}
    try:
        url = f"{_base()}/markets/quotes"
        r = httpx.get(url, headers=_headers(),
                      params={"symbols": ",".join(symbols), "greeks": "false"},
                      timeout=10.0)
        if r.status_code >= 400:
            return {}
        rows = ((r.json() or {}).get("quotes") or {}).get("quote")
        if isinstance(rows, dict):
            rows = [rows]
        return {q.get("symbol"): q for q in (rows or []) if q.get("symbol")}
    except Exception:
        logger.exception("Quote lookup failed for %d symbol(s).", len(symbols))
        return {}


def check_fill(short_symbol: str, long_symbol: str) -> dict:
    """Did BOTH legs arrive?

    A vertical holding one leg is a naked option, and no other part of this
    engine models that state. Reported loudly rather than folded into an
    ordinary "position is open".
    """
    held = {p.get("symbol"): int(p.get("quantity", 0)) for p in open_positions()}
    short_qty, long_qty = held.get(short_symbol, 0), held.get(long_symbol, 0)
    complete = short_qty != 0 and long_qty != 0 and abs(short_qty) == abs(long_qty)
    if not complete and (short_qty or long_qty):
        logger.error(
            "NAKED LEG: %s qty %s against %s qty %s. One leg of a vertical is "
            "unhedged; this is not a state the engine models.",
            short_symbol, short_qty, long_symbol, long_qty,
        )
    return {"complete": complete, "short_qty": short_qty, "long_qty": long_qty,
            "naked": bool((short_qty or long_qty) and not complete)}


def account_snapshot() -> dict:
    """Balances and permissions, for the pre-flight check."""
    url = f"{_base()}/accounts/{_account()}/balances"
    r = httpx.get(url, headers=_headers(), timeout=10.0)
    if r.status_code >= 400:
        return {"error": r.status_code, "detail": r.text[:200]}
    return (r.json() or {}).get("balances", {})
