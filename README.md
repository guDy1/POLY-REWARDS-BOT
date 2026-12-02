# poly-copy

Polymarket trading bots and research.

Research so far (Dec 2026) showed that copying profitable traders doesn't survive the copier's delay and fees, and that
speed-based market making on BTC 15-minute markets only breaks even at 1 s latency. The current experiment is
**Plan B: earning Polymarket's liquidity rewards** with a small, risk-capped quoting bot.

## Liquidity-rewards bot (`rewards_bot/`)

Polymarket pays makers a daily reward per market for keeping orders near the midpoint
([docs](https://docs.polymarket.com/programs/liquidity-rewards.md)). Each order scores `((max_spread - distance)/max_spread)^2 x size`
if it is at least the market's minimum size, both sides score best, and the pool is split by score every minute.

What the bot does every `LOOP_S` seconds, for each enabled market in `markets.json`:

1. Re-reads the market's reward pool, minimum size, max spread and end date (every 5 min). Skips the market if the pool is below
   `MIN_DAILY_RATE`, it ends within `MIN_HOURS_TO_END`, or it stopped accepting orders.
2. Reads the order book and quotes both sides at exactly the reward minimum size: a Yes bid at the best bid and a No bid at
   1 - best ask (equivalent to a Yes ask), kept inside the scoring band, post-only so it never takes liquidity.
3. If an order gets filled, it quotes the tokens it holds on the other side (sells them at the best ask/bid) instead of buying more.
4. **Jump guard:** if the midpoint moves more than `JUMP_THRESHOLD` (3c) within 60 s, it cancels that market's orders for 10 min.
5. **Budget:** buy orders never exceed `MAX_MARKET_USD` per market, and total buy orders stay under `BANKROLL - RESERVE`.
6. **Stop-loss:** marked equity (cash + positions at mid, rewards excluded) is compared with the value at the first live run;
   at `-MAX_LOSS` ($10) it cancels everything, writes `stopped` to `state/state.json` and exits. It won't restart until you delete
   that file.
7. **Self-expiring orders:** every order is GTD and expires about 5 min after posting (`ORDER_TTL_S`) unless the bot renews
   it, so a crashed bot or a sleeping PC can't leave stale orders on the book. (The paper run on Dec 2 lost $6.50 when an order
   stayed up while the bot was down and the Omar market fell from 0.62 to 0.235.)
8. Cancels all orders on exit (Ctrl+C). Logs every cycle to `state/events.jsonl`, equity to `state/equity.csv`, and daily
   reward earnings once an hour.

### Setup

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # keep DRY_RUN=true for the first run
python -m pytest -q                                      # unit tests for the quoting logic
python -m rewards_bot.bot run                            # dry run: reads live books, logs the orders it would place
```

Paper trading (no wallet needed): set `MODE=paper` in `.env` and run `python -m rewards_bot.bot run`. The bot keeps
virtual orders, fills them only when a real trade goes *through* our price (so we never assume queue priority), merges
Yes+No pairs back to $1, and accrues the rewards our estimated share would earn each cycle. The $10 stop-loss applies.
`python -m rewards_bot.bot report` prints the P&L so far (also written to `state/paper_report.json`). Reward estimates are
optimistic (see below), so the report also shows P&L with rewards cut to 25%.

Going live (7-day test, $100 bankroll):

1. Fund your Polymarket account with about $100 (pUSD on Polygon) and make one small manual trade on the website so token
   approvals are set.
2. In `.env`: `DRY_RUN=false`, `PRIVATE_KEY` (Polymarket: Settings > Export private key), `FUNDER_ADDRESS` (your wallet address
   shown on your profile), `SIGNATURE_TYPE` (1 for email login, 2 for a browser wallet). API keys are derived automatically.
3. `python -m rewards_bot.bot status` to check balance and markets, then `python -m rewards_bot.bot run`. Keep it running on a
   machine that stays on (your PC or a small VPS).
4. Kill switch: Ctrl+C, or `python -m rewards_bot.bot cancel-all`.

Other commands: `python -m rewards_bot.bot scan` ranks live rewarded markets by estimated $/day for a ~$50 two-sided quote.

### Go / no-go after 7 days
Scale up only if rewards earned minus fill losses is positive and real rewards are at least 25% of the bot's `est_reward_day`.
The share estimate is rough: it only sees aggregated price levels, so it likely overstates our share.

## Disclaimer

Trading on prediction markets carries financial risk. This project is experimental and comes with no guarantees.
Check that using Polymarket is allowed where you run the bot.
