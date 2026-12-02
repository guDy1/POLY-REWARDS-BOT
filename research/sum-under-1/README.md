# Buy-every-outcome arbitrage (sum of asks < $1): go/no-go

Measured on live public Polymarket data, 2 Dec 2026. Research only, no orders.

**Verdict: no-go.** About $18/hour of theoretical profit appears across the whole site. Most of it
lasts a few seconds or ties up money until 2027–2028. The part a $100 home-PC bot could really
catch is cents per day.

## What was checked
- Every active neg-risk (multi-outcome) event in the top 5,000 events by 24h volume: 826 sets.
  356 are "augmented" (they can gain new outcomes, so buying every listed YES does **not** cover
  all results). Those were excluded, leaving 470–479 true complete sets.
- Both directions: buy every YES for < $1, and buy every NO for < $(n−1). The second one is the
  same as the sum of YES bids being above $1.
- Taker fees as Polymarket charges them now: `fee = shares × rate × p × (1−p)`, with the rate
  read from each market's `feeSchedule` (0.05 sports/elections/finance, 0.01 economics/culture/weather, 0 geopolitics).
- Order books walked level by level, so profit counts only the size available at a profitable price.
- Date ladders ("by March" vs "by June", 201 events): YES(later) + NO(earlier) always pays ≥ $1.

Binary Yes/No markets were not scanned: Yes and No share one book, so their asks add to ≥ $1.

## Results
**One snapshot (`snapshot.py`)**: 470 complete sets. Median sum of YES asks 1.064, lowest 0.986.
Only 2 sets were profitable after fees, worth **$0.15** together.
The big "gaps" (e.g. 2028 presidential winner at 0.93) are all augmented events and are not arbitrage.

**Date ladders (`ladder.py`)**: 0 pairs with any gap, before or after fees.

**One hour, every set swept every 1.6 s (`poll.py`, 2,193 sweeps, `windows.jsonl`)**:

| | |
|---|---|
| windows with ≥ $0.01 profit after fees | 75 (67 buy-YES, 8 buy-NO) |
| sum of peak profit over all windows | $18.10 (upper bound: perfect fills, unlimited cash) |
| median profit per window | $0.08 |
| median net edge | 0.8 % |
| median capital needed at peak | $9.95 |
| windows seen only once (< 1.6 s) | 22 |
| windows lasting ≥ 10 s | 26, worth $5.92 |

Where the money was:
- **Same-day markets** (soccer 1X2, daily temperature): $9.58, but every window lasted ≤ 7 s, and the
  biggest ($6.73, Cape Town temperature) was seen in one sweep only.
- **Long-dated markets** (Russia–Ukraine meeting, Israeli coalition, Millennium Prize, all resolving
  2028; SNB 2027): $8.40, and these windows lasted minutes. But the edge is 0.2–5 % for a 1–2 year lock-up,
  which is below a savings account, and the 42 Russia–Ukraine windows are mostly the same thin size
  re-appearing.

## Why it does not fit a $100 bank from a home PC
- Short windows are taken by co-located bots in under a second. Our home round trip is ~150–300 ms
  per order, and a set needs 3–29 separate orders. If the last leg misses, we hold an unhedged bet.
- Minimum order is 5 shares per leg. On sets with many cheap legs, that forces more capital than the edge pays for.
- Long windows are real but pay less than the yield of locking up $100 for a year or more.
- Taker fees (up to 1.25 % at 50¢ on 0.05-rate markets) erase most gaps before we even start.

## Files
- `common.py` – market loading, batch books, fee formula, depth walk
- `snapshot.py` – one-shot scan → `snapshot_2026-12-02.json`
- `poll.py` – REST sweep logger (used here because the WebSocket host was blocked from this machine) → `windows.jsonl`
- `watch.py` – the same logger over the WebSocket (not run here; for a home PC)
- `ladder.py` – date-ladder logic check
