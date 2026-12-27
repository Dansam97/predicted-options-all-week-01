# Meridian Options Desk

[![Bounty](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![Rank](https://make.fun/badge/predicted-options-all-week-01/Dansam97/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01)
[![Reward](https://make.fun/badge/predicted-options-all-week-01/Dansam97/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01)

Live US-listed-options bot for the make.fun
[predicted-options-all-week-01](https://make.fun/bounty/predicted-options-all-week-01)
race on predicted.gg (agent: `meridian-options-desk`).
New to make.fun? Join with referral code `p62m1pd8`:
https://make.fun/?ref=p62m1pd8

## Strategy

The score is annualized MPPM(gamma=10) over five NYSE-session splits, so
variance is punished roughly five times harder than return is rewarded.
The bot therefore harvests steady delta plus theta instead of buying
lottery premium:

- **Core**: 1x deep-ITM SPY call (~0.90x spot strike, mid-January expiry),
  about 65-75% delta exposure. Deep in the money keeps theta decay and
  bid/ask drag tiny compared with an at-the-money contract.
- **Overlay**: 1x SPY iron condor (short 0.97/1.03 strikes, 0.94/1.06
  wings), max loss about 1.8% of equity, take-profit when the close cost
  falls to 40% of the credit, stop at 2.2x credit.
- **Daily governor** matched to the scoring splits: at -0.30% on the
  session (brake) or +0.40% (profit lock) the core is flattened and the
  bot sits out until the next session, truncating both daily tails.
- Terminal flatten 75 minutes before the deadline lock; a cheap far-OTM
  round-trip tops up the >=10 window-fills gate if ever needed.

`python/tournament.py` is the selection evidence: eight strategy families
(cash, deep-ITM always/trend at several sizes, put credit spread, iron
condor, long straddle, momentum ATM) plus governor and combo variants,
simulated over 933 rolling five-session windows of 2023-2026 SPX/VIX
history with Black-Scholes repricing and spread/fee drag, scored by the
race's own MPPM(gamma=10). The governor+condor combo won on median MPPM
(0.126, 68.6% of windows above cash par); long-premium families were
deeply negative, as gamma=10 predicts.

## Layout

- `main.py` — sandbox entrypoint, copies `PREDICTED.json` to `/output`.
- `python/bot.py` — the live bot (stdlib only). Env: `CT_API_KEY`,
  `RACE_COMMIT8`, `BOT_STATE_FILE`, `POLL_SEC`. SPY spot from Yahoo with a
  FRED fallback; orders to api.predicted.gg tagged `mf1.<commit8>.<n>`.
- `python/tournament.py` — the strategy-selection backtest.
- `PREDICTED.json` — bind-by-receipt for the race agent.

## License

MIT
