# Live QQQ models

Three models trade QQQ same-day debit verticals side by side, 2 contracts each from 2027-01-04. None predicts price: each waits for a
pattern in past bars and bets that what usually follows will follow again.

Figures as of 2026-12-31. Settings on `/trading/settings` override what is written here.

## What each one uses

| Model | The bet | Variables | Chart | Entry hours (ET) |
|---|---|---|---|---|
| Pullback | A trend resumes after a small dip | Session VWAP, 20 SMA, 9 EMA | 5-minute | 10:00-15:30 |
| Squeeze | A quiet, tight range breaks into a bigger move | Bollinger (20, 2 SD) inside Keltner (20 EMA, 2.0 ATR) for 5 bars, then a breakout, session VWAP | 5-minute | 10:30-14:30 |
| Band touch | A stretched price snaps back | Bollinger (10, 2 SD), 10 SMA turning, 9 EMA, market breadth (ADDQ) | 1-minute | 9:40-15:30 |

No model uses the macro reading, news sentiment or volume expansion to choose calls or puts. Pullback and squeeze use
bar volume only through VWAP. An unusually high VIX stops new entries when that limit is set.

## Trade rules

| Model | Spread (ATM) | Trades a day | Exits (force close 15:35) |
|---|---|---|---|
| Pullback | $2 | 2, a 3rd and 4th only after wins | +60%; flat after +25%; give back 30 points after +40%; -40% |
| Squeeze | $2 | 1, each further one only after a win, max 4 | +100%; flat after +25%; give back 40 points after +50%; -40% |
| Band touch | $3 | 2, a 3rd and 4th only after wins | +40%; back to 10 SMA with 20%+; +20% after +30%; -35% (1 min); 40 min |

Contracts, trades a day and free trades for each model are on the settings page ("Live models" card).

Account-wide daily loss limit (`TRADING_MAX_DAILY_LOSS_DOLLARS`, on the settings page): $200. It is counted from the day's highest result (`TRADING_DAILY_LOSS_FROM_PEAK`). Once the day's closed
trades are down that much, no model opens a new one.

## Replay (real traded option prices, fees included, 2c slippage, 1 contract)

| Model | Sessions | Trades | Win rate | EV per trade | Total |
|---|---|---|---|---|---|
| Pullback | 58 to 2026-12-24 | 154 | 49% | +$1.80 | +$272 |
| Squeeze | 58 to 2026-12-24 | 30 | 53% | +$9.40 | +$283 |
| Band touch | 60 to 2026-12-29 | 168 | 64% | +$3.80 | +$635 |

The rules were chosen on these same sessions, so expect live results to be worse.

## Live record (trade journal, before fees, to 2026-12-31 mid-morning)

| Model | Trades | Wins | Result |
|---|---|---|---|
| Pullback | 16 | 12 | +$362 |
| Squeeze | 4 | 2 | +$24 |
| Band touch (since 2026-12-30; $2 wide until 2026-12-31) | 4 | 3 | +$29 |

Some early pullback trades were 2 contracts. These samples are too small to rank the models.

## Code

`trading_engine/pullback9.py`, `trading_engine/squeeze_preview.py` and `squeeze_live.py`, and `slope_turn` /
`slope_refusal` in `trading_engine/nodes.py`.
