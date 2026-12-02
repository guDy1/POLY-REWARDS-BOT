# Polymarket Copy Trader

Find profitable **directional** traders on Polymarket, test whether copying them is still profitable after the
copier's delay, slippage and fees, and copy them only if it is.

## Pipeline

1. **Discover** (`copytrader.discovery`): pull candidate wallets (leaderboard + active traders) from the public
   Polymarket Data API and score them on realized PnL, win rate, trade count, and how directional they are
   (filter out market makers, arbitrageurs and wallets that mostly hold both sides).
2. **Backtest** (`copytrader.backtest`): replay each candidate's historical trades as if we copied them
   `COPY_DELAY_S` seconds later, at the price available then, minus fees and slippage. A trader passes only if the
   *copied* PnL is positive with enough trades to be meaningful.
3. **Copy** (`copytrader.execution`): watch passing wallets and mirror their new trades, sized by
   `COPY_FRACTION` and capped by `MAX_POSITION_USDC`. Paper mode is the default; live trading needs `LIVE=1`.

## Quick start (from `copy_trader/`)

```bash
cd copy_trader
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env              # copy_trader/.env, separate from the rewards bot's
copytrader discover --limit 50          # rank candidate wallets
copytrader backtest 0xWALLET            # simulate copying one wallet
copytrader copy --paper                 # paper-copy wallets in watchlist.json
pytest
```

## Layout

```
src/copytrader/
  config.py       settings from .env
  api.py          thin Polymarket Data API client (public, no key needed)
  discovery.py    find and score directional traders
  backtest.py     simulate delayed copying with fees and slippage
  execution.py    paper / live copy loop
  cli.py          command line entry point
tests/
```

## Status

Scaffold. Earlier research in this repo (see the root README) found copy-trading didn't survive delay and fees, so the backtest
is the gate: nothing is copied live unless it passes.
