# POLY-REWARDS-BOT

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
3. If an order gets filled, it quotes the tokens it holds on the other side (sells them at the best ask/bid) instead of buying more,
   but never below what it paid + `EXIT_EDGE` (1c). In a backtest of 4,509 real maker fills this halved the average fill
   loss compared with selling into a dip (-0.52c vs -1.01c per share).
4. **Jump guard:** if the midpoint moves more than `JUMP_THRESHOLD` (3c) within 60 s, it cancels that market's orders for 10 min.
   Between cycles a **fast check** re-reads the books of every market with buy quotes out every `FAST_CHECK_S` seconds (2 s,
   one batched request for all of them), so a jump pulls our quotes within about 2 s instead of up to 20 s. The Live tab checks every 0.5 s. In 7 days of trades
   on 40 rewarded markets (121 jumps), 77% of the volume that hit the resting side during a jump settled in the same
   block as the first jump trade, which no polling speed can avoid; 0.5 s instead of 2 s saves roughly 4% of the rest.
5. **Budget:** buy orders never exceed `MAX_MARKET_USD` per market, and total buy orders stay under `BANKROLL - RESERVE`.
   It never buys a token priced above `MAX_BUY_PRICE` (0.90); in a backtest those fills lost the most (about 5c per share). `MIN_BUY_PRICE` (Rules window, off by default) sets a floor the same way. `EXIT_DEPTH_MULT` (Rules window, off by default; 10 when switched on) buys only while the bids within 2c on that token are worth at least that many times the order: a bigger order is cut down to fit, and below the reward minimum the market is skipped (Scanner: "thin exit").
6. **Stop-loss:** marked equity (cash + positions at mid, rewards excluded: reward payouts sent to the wallet during the session are taken out, since v1.40) is compared with the value at the first live run;
   at `-MAX_LOSS` ($10) it cancels everything, writes `stopped` to `state/state.json` and exits. It won't restart until you delete
   that file.
7. **Self-expiring orders:** every order is GTD and expires about 5 min after posting (`ORDER_TTL_S`) unless the bot renews
   it, so a crashed bot or a sleeping PC can't leave stale orders on the book. (A test run on Dec 2 lost $6.50 when an order
   stayed up while the bot was down and the Omar market fell from 0.62 to 0.235.)
8. Cancels all orders on exit (Ctrl+C). Logs every cycle to `state/events.jsonl`, equity to `state/equity.csv`, and daily
   reward earnings once an hour.

### One-file app: PolyRewardsBot.exe (easiest)

Every push to `main` builds **`PolyRewardsBot.exe`** (the control panel and the bot in one file, no Python needed) and publishes it
as a numbered [release](../../releases/latest): v1.0 first, then v1.1, v1.2, and so on (the version shows in the panel's
title bar). Put it in a folder of its own and double-click it. It keeps
`state\`, `state_console.log`, `markets.json` (created on first start) and an optional `.env` next to the exe.

**Update…** in the panel downloads the newest build and reopens the panel; a running bot keeps going on the old version
until its next start. Because the repo is private it uses the GitHub login that Git for Windows stores (it asks you to
sign in once), or `GITHUB_TOKEN=...` in `.env`.

To build it yourself: `pip install -r requirements.txt pyinstaller` then `python build_exe.py` (Python 3.11-3.13).

### Control panel (from source)

Double-click **`Bot Control Panel.bat`** (same style as the arbitrage scanner's panel). A window opens with:

- **Start**: runs the bot in the background (no console window). The first time in a new folder it creates `.venv` and
  installs the packages by itself (a minute or two). It trades live with the keys in `.env`; pick how long to
  **Run for** (until Stop, 1 h, 6 h, 24 h, 3 or 7 days).
- Start, Pause, Stop and the Kill switch sit in a 2x2 grid. Beside them: the **Run time** (all sessions), and
  **ROI per day** and **ROI per month**: total profit (trading P&L + rewards Polymarket paid, all sessions) over the
  money the first session started with, scaled from the run time. The month is a straight 30-day projection of the
  daily rate, so only an estimate.
- **Pause / Resume**: pausing cancels every open order and stops quoting, but the bot keeps running and the stop-loss keeps
  watching any positions. Resume quotes again within a second.
- **Stop**: shuts the bot down cleanly (in live mode it cancels all orders on the way out).
- P&L cards: equity, **Trading P&L** (every trade in the wallet: closed trades from Polymarket's record plus open
  positions at their price now; the sub-line shows this session's), **Rewards** paid (every day logged by any
  session, each day once), **Total P&L** (the two together), **Open positions** (how many
  positions we hold, what they are worth at the mid and their P&L against the buy price), and how much room is left
  before the `MAX_LOSS` stop-loss. Reward estimates are shown as the bot computes them (no 25% cut since v1.26).
- Tabs for **Markets** (quoting / skipped / pulled and why, mid, position, our orders, their cost, **Min shares**,
  estimated share, **Est$/day**, **1d ROI%** (Est$/day ÷ order cost, display only), the market's **Pool $/day**, and
  **Exit ±2c** / **Exit ±1c**: dollars of bids within 2c / 1c of the best bid on the token we buy or hold, the thinner
  side if both, i.e. how much we could sell without moving the price more than that), **Fills** (every open position: bought at,
  market, token, shares, buy price, price now, cost, value, P&L and P&L %, est. rewards so far, how long it has been
  held, its resting exit order, and what the auto-sell will do next: the hedge countdown, a big-drop hold until a set
  time, or held by hand), and an **Event log**. Everything refreshes every second from the files in `state/`.
- **Changing settings while it runs:** Run for, Bankroll, Stop-loss, Position stop, Hedge after and Back off stay editable while the bot
  runs. A second after the last change the panel hands them to the bot, which applies them at once (re-sizing its
  orders) and logs "Settings changed" with old -> new values, or "Settings NOT applied" and why. Run for counts from
  the moment of the change. Only the mode needs a restart.
- **Reset session…**, **Open folder** and **Open log** sit in the top bar next to Update… and act on the open tab.
- **Reset session…** (when stopped) moves `state/` to `state_archive/<date>/` so the next run starts from zero, e.g. after the
  bankroll changed. It is no longer needed after the stop-loss (see below). Archived sessions still count in the Results tab.
- **Trade history** tab (after Scanner): closed trades only (open ones are in Fills): every buy matched with what closed it, first in first out: a sale (the bot's
  resting sell, the hedge, the kill switch, a position stop, or outside the bot: by hand or while it was off), a
  Yes+No merge, or the market resolving, with the hold time and P&L. Live reads Polymarket's
  own record of the wallet (its public address is saved in `live\wallet.json` when the live bot starts; no keys),
  so it is right even for trades made outside the bot. It loads when the panel opens (the cards use it too, so they
  are right before Start and don't jump when the bot starts), then every 5 s, and about 5 s after a fill or sale,
  also while the bot is stopped. A position that resolved but is not redeemed yet is dated when the market resolved.
  **Est. rewards** is the bot's estimate of what quoting that market earned from the previous trade there up to this
  one, scaled by the reward calibration (below). The
  Fills tab drops a buy once the wallet no longer holds it, and when the bot is stopped the Open positions card shows
  what the wallet holds now.
- Columns can be dragged to any width (a scrollbar appears when they don't fit), and to a new place: drag a column's
  heading onto another. This works on every table (Markets, Fills, Scanner, Trade history, Event log, Results).
  Click a heading to sort by it (again to reverse); Alt-click or Shift-click another heading to add it as the next
  sort key. Totals rows stay at the bottom. Widths, order and sort are remembered in `live\column_widths.json`.
- Every time in the panel is shown in UTC-3 (set `PANEL_UTC_OFFSET` in `.env` for another offset), including the
  times inside Event log messages and the Results days.
- **Avoid this market** (Fills and Trade history): adds the selected market to `live\blocked_markets.json` (it
  outlives Reset session). The running bot pulls its buy orders there within a cycle ("Market blocked by hand"),
  still sells what it holds, and the scanner skips it. **Blocked markets (N)…** in Trade history lists them and can
  remove one.
- **Reward calibration**: every reward estimate (Markets Est$/day and ROI, the rewards card, Trade history and Fills)
  is multiplied by what Polymarket actually paid ÷ what the bot estimated over the last 7 finished UTC days (kept
  between 0.2 and 2.0). The rewards card shows the factor, e.g. "×0.92".
- The Run time box shows when the session started ("since 03 Dec 20:46", your local time).
- **Markets** ends with a totals row: the order cost, the est. $/day, and the 1d
  ROI of the whole (est. $/day ÷ order cost). An **Age** column shows how old each market is (Scanner too, next to
  **Swing 1h**, the price range of the last hour).
- **Fills** has two buttons for the selected position: **Close position** (the running bot sells it at market now,
  then makes no new buys there for the hedge cooldown) and **Don't hedge** (keep holding: no hedge, position stop or
  resting exit sell for it; **Resume hedging** undoes it; the kill switch and the stop-loss still apply). Kept
  positions show "off: held by hand" under Auto-sell.
- A **Rules** button (next to Update…) opens a window that lists every rule the bot uses, with an on/off box and its value where that makes sense, saved in
  `live\rules.json` and given to the bot when you press Start (a running bot keeps its rules until Stop + Start):
  - Picking markets: skip sports / esports matches and short events, and weather / sports lines / short-term crypto /
    one-day markets (both keyword lists editable, one regular expression per line); **min 1d ROI 25%** and **max 24h
    volume $5,000** (on by default: in the Dec 3 research those markets lost 2-3x their rewards in fills); min 24h
    volume (off); thin-book floor $250; min pool $10/day; max spread 3c; min 3 days to the end; max 10c move in a day;
    rescan every 20 min.
  - Money: max 40% of the bankroll in one market; never buy above 0.90; sell held shares at least 1c over cost.
  - Risk: jump guard (3c within 60 s, then 10 min pause); 30 min without buys after a hedge or a position stop; stop
    quoting 48 h before the end; orders expire after 300 s; fast price check every 0.25 s (one batched `/books` request; 0.25 s is the lowest it allows, far under
    Polymarket's 500 requests per 10 s); live websocket feeds.
  - The boxes above the cards (bankroll, stop-loss, position stop, max markets, hedge after, back off, run for) are
    listed there too.
- Market names open their Polymarket page on a click; right-click (or Ctrl+C on selected rows) copies the link.
- The **Markets** tab shows each market's **Order cost** (shares x price of our open orders) and **Min shares**: the
  fewest shares that earn rewards there.
- The **Scanner** tab shows each candidate's **Min cost** and **Vol 24h** (dollars traded in the last day), and in orange the best pools it left out because their
  minimum order costs more than one market's share of the bankroll, with what a minimum order there would earn.
- A **Results** tab adds up every session of the live bot (current and archived): run time, start and end equity,
  trading P&L, rewards **earned** (a day's total split over the sessions that ran that day) and **received** (what
  Polymarket actually sent to the wallet, just after midnight UTC), total, ROI, $/hour, max drawdown, average $
  deployed (buy orders + shares held), reward per $ per day, P&L per fill, fills, hedges / kill switches, markets
  quoted, and sessions won / lost. A payout that lands while a session runs is not counted as trading profit.
  A **By day** tab next to **Sessions** splits the same results by day (UTC-3): trading P&L, rewards earned and
  received (a payout is put on the day it was earned for), total, fills, deposits and the end equity.
- The cards show **Rewards earned** this session and **Rewards received** (all payouts sent to the wallet).
- **Markets** and **Scanner** show **Sides** (YES + NO, or one side and why, e.g. "NO min $17.60 > $4.73") and
  **Depth ±5c** ($ resting within 5c of the mid, what the thin-book floor checks).

**One bot: Live.** Its files are in `live\` and it trades real money only (see Live trading). A setting can be changed
with a `BOTlive_` line in `.env`, e.g. `BOTlive_LOOP_S=30`.

**The paper bot was removed in v1.30**, like the $100 and $500 tabs before it (v1.17). Their files stay where they
were (`paper\`, `paper-500\` and `state\` next to the exe) and are left out of Results. If one of those bots is still
running, a note at the top of the window says so and **Stop them** ends it.

Closing the window asks whether to keep the bot running. Re-open the panel any time and it picks the bot back up,
including one started outside the panel (its numbers are live and Stop ends it).

Under the hood: the bot rewrites `state/bot_status.json` every cycle, pauses while `state/bot.pause` exists and stops when
`state/bot.stop` appears. `RUN_FOR_S` makes it stop by itself after that many seconds. Console output goes to
`state_console.log`.

### Updating

Double-click **`Update.bat`** or press **Update…** in the control panel. It downloads the latest `main` from GitHub, shows
which files changed, and copies them in after you confirm. `.env`, `state/`, `state_archive/`, logs and `.venv` are never
touched, and every replaced file is backed up to `update_backup/<date>/`. It is safe while the bot is running: the bot is
not stopped and keeps its current code until its next start, and existing `.bat` files are left for the next update.

The repo is private, so the updater needs GitHub access: with [Git for Windows](https://git-scm.com) installed it signs in
through the browser the first time; without git, put a GitHub token with read access to the repo in `.env` as
`GITHUB_TOKEN=...`.

### Live bot behind Mullvad (Docker + Gluetun)

The Live tab can run the bot inside Docker, with all of its connections going through Mullvad. Nothing else
changes: same panel, same Start / Pause / Stop / Kill switch, same settings boxes, same Markets / Fills / Event log,
same files in `live\`. The status line says "via Docker + Mullvad" while it runs. The exe's version number goes into the
image too, so the panel no longer warns that the bot "still runs an older version" after a restart.

- **Kill switch:** the bot's container has no network of its own (`network_mode: service:gluetun`). It uses
  [Gluetun](https://github.com/qdm12/gluetun)'s, whose firewall lets nothing out except the WireGuard tunnel: if the
  tunnel drops, the bot loses the internet instead of falling back to your normal connection. The bot only starts
  once the tunnel is up; if it can't come up, Start says so and nothing trades. Orders still expire by themselves
  5 minutes after the last renewal.
- **Secrets** stay in `.env` next to the exe. It is mounted read-only into the container, never built into the image
  or shown by `docker inspect`.
- **Location check:** the bot still asks Polymarket whether trading is allowed, and now Polymarket sees the
  Mullvad exit. Set `MULLVAD_COUNTRIES` to a country where Polymarket allows trading (see
  [geoblocking](https://docs.polymarket.com/polymarket-learn/FAQ/geoblocking)).
- Only the bot goes through the VPN. The panel itself (Trade history, wallet balance, Update) still reads
  Polymarket's public data and GitHub over your normal connection.

Setup (once):

1. Install [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/) (WSL 2 backend). You don't need to open it: Start opens it if it isn't running and waits for it.
2. In your Mullvad account open **WireGuard configuration**, generate a key and download one Linux config file.
3. In `.env` next to the exe set `MULLVAD_WG_PRIVATE_KEY` (the file's `PrivateKey`), `MULLVAD_WG_ADDRESSES` (its IPv4
   `Address`, e.g. `10.64.12.34/32`), `MULLVAD_COUNTRIES` (e.g. `Netherlands`) and optionally `MULLVAD_CITIES`. Write no
   comments after these values.
4. Press Start in the Live tab. The first start builds the bot's image (a minute or two); later starts take seconds.

With `MULLVAD_WG_PRIVATE_KEY` set the Live tab always uses Docker; `LIVE_IN_DOCKER=false` in `.env` goes back to the
plain local bot. The exe unpacks `docker-compose.yml`, the `Dockerfile` and the bot's code to `docker\` next to it,
so the container always runs the same version as the panel. To check the VPN: `docker logs rewards-vpn` shows the
public IP and country. From source, `docker compose up -d --build live` does the same as Start.

### Setup

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # keep DRY_RUN=true for the first run
python -m pytest -q                                      # unit tests for the quoting logic
python -m rewards_bot.bot run                            # dry run: reads live books, logs the orders it would place
```

Reward estimates are optimistic: on Dec 3 Polymarket paid about half of the bot's estimate for the live run ($0.59 of
$1.15).

### Live trading (Live tab)

Live trading is only offered in the panel's **Live** tab, and its files are in `live\`. That tab always trades real
money, and Start begins right away without a confirmation box. Pick how much the bot
may use in its **Bankroll** box: **Whole balance** (the bot reads your Polymarket cash + positions when it starts and
again every 5 minutes while it runs, so a deposit is used without a restart) or any amount you
type, e.g. `30`. In the **Stop-loss** box type a share of the bankroll (`10%`, the default) or a dollar amount (`3`).
The rest scales with the bankroll: about 4% (at least $1) is kept back and the rest is split over 4 markets. For $25
that is $1 reserve, 4 x $6 and, at 10%, a stop at -$2.50. At about $6 a market the
bot can only afford one side of the book (a 20-share bid on the cheaper token), which earns about a third of a two-sided
quote's reward, so the scanner only picks markets where that side fits. Only one tab can trade live, because two live
bots on one wallet would cancel each other's orders.

Big-drop hold (`HOLD_DROP_PCT`, 20%, and `HOLD_MAX_H`, 6 h; Rules → Risk): when a fill's hedge is due and the bid is
20% or more under the buy price, the bot doesn't sell at market. It keeps the shares with the usual resting sell and
makes no new buys in that market; if they are still held after 6 h it sells at market then. Each hold is tracked: when the shares are gone, `holds.csv` gets what they closed at against what the market sell would have paid (Event log "Big-drop hold: result"; the Fills tab shows the running total). Research (Dec 4, 7,515
replayed fills): after a 20%+ drop, selling at market lost 8-20c a share against 2-11c for holding, and holding did
worse only 10-25% of the time. The kill switch, the stop-loss and the Fills tab's Close position still sell at once.
Since v1.46 a hold is sticky: once a token is held, the hedge doesn't sell it on a later check when the bid has
recovered to less than 20% under (the Amazon NO bought at 0.28 was sold at 0.23 that way), and the hedge timer starts
from the buy time even after a restart (`held_since` in `state.json`).

Small fills: Polymarket's minimum order is 5 shares, so a position under that can't get a resting sell. When the
bid reaches entry + 1c the bot sells it at once with a fill-and-kill order ("Sold at entry + 1c (under 5 shares)").

Stop-loss: when it fires the bot cancels every buy order but keeps running in exit-only mode (header "Stop-loss:
selling held shares"): it still runs the resting exit sells, the hedge and the big-drop hold for what it holds, and
stops by itself once nothing is held. **Start** (after a confirmation) clears the stop and resumes buying without a
Reset session; the stop-loss then counts from the drawdown at that moment.

A deposit made while the bot was stopped, or while an older version ran, is found the same way on the first check
after a restart: that check covers everything since the last one (or since the session started), and it runs one
minute after the start (not five).

Every deposit and withdrawal found is kept in `live\transfers.csv` (date, amount, running total, P&L baseline after
it; it outlives Reset session), and the Results tab lists them under "Deposits & withdrawals": the first start, each
deposit/withdrawal, and any change of balance between one session's end and the next one's start, with the net
money put in and the real result (equity now − money put in). The sessions table has a Deposits column.

Trade log (`TICK_LOG`, on; Rules → Risk): the bot writes every trade and every best bid / ask change in the markets it
quotes, with its own bid at the time, to `state\ticks\<date>.jsonl` (past days gzipped and kept for good). It is data for
testing later whether pulling our bid when a big sell sweeps toward it would pay.

Deposits and withdrawals while the bot runs don't count as profit or loss: every 5 minutes the bot compares the change
in cash with what the wallet's own Polymarket activity moved (trades, rewards, redemptions); anything over $1 beyond
that is money added or taken out, and it moves the P&L baseline (Event log: "Deposit"; the Equity card shows the
total). It is judged one 5-minute window late, so Polymarket's record has every trade of it; stop the bot before a
withdrawal so the stop-loss doesn't see it as a loss in between. With a % stop-loss the limit is a share of the start
plus deposits.

Polymarket only accepts orders from permitted locations. Live mode asks Polymarket's own location check
(`https://polymarket.com/api/geoblock`) before signing in and every `REGION_CHECK_MIN` minutes (30). If the answer is
"blocked", the bot pulls its orders and stops. If the check can't be reached, it doesn't start, or, while running, it pulls
its orders and retries every minute. There is no way to switch this off.

Setting up with a Phantom wallet:

1. Sign in to polymarket.com with Phantom, deposit what you want to trade with (Polymarket trades in pUSD on Polygon), and make one small
   manual trade so the trading approvals are set.
2. Put these in `.env` next to the exe. The file never leaves your PC, and the bot never logs the key.
   - `PRIVATE_KEY`: Phantom > Settings > your account > Show private key (the Ethereum/Polygon one).
   - `FUNDER_ADDRESS`: the account wallet address in Polymarket's profile menu (not your Phantom address).
   - `SIGNATURE_TYPE=3` for a Polymarket account created on or after May 4 2026 (deposit wallet), or `2` for an older
     account made with a browser wallet.
3. In the Live tab press Start. Before the first order, the bot checks your location, signs in, and reads the balance.
   With a deposit wallet (`SIGNATURE_TYPE=3`) it also asks the wallet on Polygon, read-only, whether it accepts the
   order signature, and names the problem if not: the wallet is not set up on-chain yet, or `PRIVATE_KEY` is not the
   key that owns it. If the wallet takes the owner's plain signature instead, the bot signs that way. If Polymarket
   rejects 3 orders in a row for their signature, the bot cancels everything and stops. If anything is wrong it stops
   and says why in the header. `POLYGON_RPC` in `.env` can point the check at your own Polygon node.
4. **Kill switch** (red button in the Live tab): after one confirmation the running bot, already signed in, cancels
   every order, sends a market sell (FAK) for every position in the wallet at the same time, and stops. The event log
   shows what each sell got against the price before and how long it took. With no bot running it starts one just to
   sell (`python -m rewards_bot.bot kill`), which takes longer because it has to sign in first. **Stop** only cancels orders and keeps the
   positions; `python -m rewards_bot.bot cancel-all` does the same. Orders also expire by themselves 5 minutes after the
   last renewal.
5. On start the bot reads the positions already in the wallet: they count in the whole-balance bankroll and in equity
   from the first cycle (at the book mid, or Polymarket's own price for a market not loaded yet), so the P&L baseline
   includes them, and their markets are loaded so the bot keeps offering those shares for sale at entry + 1c or better.

**Position stop** (optional, off by default): sells one position at market when what the book pays for it (the best
bid) falls a set distance under its average buy price: cents (`5c`) or a percent (`30%`). The market is then sell-only
for 30 minutes. In a backtest of 4,509
real maker fills over 7 days (24 h window, exits at entry + 1c), every stop lowered the average result: no stop
-0.52c a share, 5c stop -1.34c, 10c -1.50c, 30% -1.27c, 50% -1.02c. A 5c stop cut the bad tail (worst 1% of fills
-18c instead of -26c) but not the worst case (-42c), because prices that crash usually gap past the stop. Most dips
against a maker bounce back, and the stop sells them at the low.

**Hedge after a fill** (default 60 min since v1.63, was 3 min): a filled token is first offered for sale at entry + 1c or
better. If it is still held after the **Hedge after** time, the bot first offers it at the best ask with no entry floor for
**Passive exit** minutes (`PASSIVE_EXIT_MIN`, default 30, Rules window; "passive_exit" in the Event log), then cancels that
market's orders and sells it at the best bid ("Hedge after fill" and "Hedge: market sell"). The box takes any number:
`60`, `90 min`, `2h`, up to 7 days, or off; the list offers off / 3 / 15 / 30 / 60 / 120 / 360 min. A saved "3 min" (the old
default) moves to 60 min once. Why (live Dec 8-15, 70 buy fills, `research/live-week2`): the price falls ~4c a share in the
first minute after a fill and is back to about +0.9c by 6 h, so the 3-minute hedge sold at the bottom (16 hedges -$25.50 vs
9 resting exit sells +$18.13); a replay of the fills puts a 60-minute timer at about +$12 per week. The big-drop hold's
6 h market sells landed 16c under the mid in total on thin books, hence the passive step. Set it with
`HEDGE_AFTER_MIN` (0 = off) or the box, which also works while the bot runs.

**Live feed (websocket, v1.27).** The bot follows Polymarket's websocket feeds while it runs (`STREAM=false` turns
them off). They only read; orders still go through the REST API.
- *Prices:* the book of every token we quote is pushed to the bot as it changes. If a quoted market's mid moves 3c or
  more within 60 s (the jump guard), its orders are cancelled at once and it pauses 10 min. If the mid moves one tick or
  more from where our quotes were made, the bot re-quotes around the new mid (at most every `STREAM_REQUOTE_S`, 2 s).
- *Our fills (live only):* the user feed, signed in with the API key the bot already has, reports our trades the moment
  they match. The bot logs "Fill (live feed)", cancels the unfilled rest of that order, blocks new buys in that market
  until the positions feed shows the shares, and starts the Hedge after timer from the fill time.
  A trade is taken from whichever of its messages arrives first (matched, mined or confirmed), so one lost message
  no longer hides a fill (a 20-share buy on Dec 3 was only seen by the 20 s REST check).
- *Fill prices:* a sale made by the hedge, kill switch or position stop is logged at the average price it really got
  (0.06 for the SpaceX hedge on Dec 3, not the 0.075 mid), and a buy that shows up before Polymarket's average price
  does is logged at our order's price.
- *Hedge:* when the hedge time comes the bot runs a cycle at once, reads the book and sells at market (live: a
  fill-and-kill sell into the bids). Like a position stop, the market then gets no new buys for 30 minutes (on Dec 3
  the bot bid again in the SpaceX market seconds after hedging out of it).
- If a feed drops it reconnects by itself ("Live feed" in the Event log) and the 2 s REST check covers the gap.

**Back off** (default off): quote this many ticks behind the best bid and ask (`BACK_TICKS`), never outside the
market's max spread. Fewer fills, but rewards fall faster: on Dec 3 books one tick back kept about 52-57% of the
estimated rewards (70-77% on ±6.5c markets), two ticks about 20-26%, while fills in 7 days of trades fell from 7.2
to 4.5 a market-day at 1c back and 2.6 at 2c.

**No averaging down.** Once the bot holds shares of a token it only offers them for sale (at entry + 1c or better) and
never bids for more of that token, so one market holds at most one fill per side. Buying the other token of the same
market is still allowed, since a Yes+No pair is worth $1. (Before v1.25 a market could keep buying until its budget
was used, e.g. 20 G2 Yes at 13c and then 20 more at 10c.)

**Money goes where it earns most.** **Max markets** (default 4, no upper limit) sets how many markets the scanner picks. Markets where we still hold shares from an earlier pick are sold off on top of that (shown as "Selling held shares, no buys" and "selling N held" in the title); they place no buy orders. Each pick first
gets what its minimum order costs, then the rest of the bankroll goes to the markets with the best estimated $/day per $
of order cost, with no market above 40% of the bankroll (the rest moves on to the next best), and orders grow to use it (bigger orders earn a bigger share of the pool). A market's budget goes only to the sides whose minimum order fits it, and to whichever scores more per dollar: one side (Polymarket counts a one-sided order at 1/3 when the price is 10-90c) or both sides with equal shares. At 11c that is all on YES; near 50c it is both. `SIZE_BY_POOL=false` goes back to
minimum-size orders and an equal split. All the boxes (Run for, Bankroll, Stop-loss, Position stop, Max markets, Hedge after, Back off) are
saved as the defaults for next time on every change, and updates keep them (`panel_settings.json`).

Live trading keeps every rule from the paper tests: the jump guard, selling filled shares at entry + 1c or better, no buys
above 0.90, the share cap, and the stop-loss.

Other commands: `python -m rewards_bot.bot scan` ranks live rewarded markets by estimated $/day for a ~$50 two-sided quote.

### Market scanner (picks the markets)

With `AUTO_MARKETS=true` (the default) the bot chooses its own markets instead of `markets.json`. When it starts and every
`SCAN_EVERY_MIN` minutes (20) it pulls the ~1,000 highest-paying rewarded markets, drops the ones that don't fit (pool below
`MIN_DAILY_RATE`, a minimum-size quote costs more than `MAX_MARKET_USD`, ends within `SCAN_MIN_DAYS_TO_END` days, price near 0
or 1, moved more than `SCAN_MAX_DAY_MOVE` in a day (Polymarket shows 0 for markets under a day old, so the swing pause
below covers those), weather / sports / short-term crypto / one-day event markets, and short-lived events: esports and sports matches,
tournament stages, "today" / "this week" markets), reads the
order books of the top 250, skips books wider than `SCAN_MAX_SPREAD` (3c), estimates our share and $/day at the minimum size
counting the share as at most `SCAN_MAX_SHARE` (50%), and picks the best until `MAX_MARKETS` (4) or
`BANKROLL - RESERVE` is used up. Before picking a market it reads the last hour of its price history and skips it if
the price ranged more than `MAX_SWING_1H` (20c; Rules window); the bot also stops quoting a market it already has
while its mid ranges more than that over the last hour (Markets: "Skipped: swing 46c in 1h"). Research (Dec 4, 7-day
replay of 263 markets): fills after a 20c+ swing lost $1.93 each against about $0.75 otherwise; a 1 h window at 20c
came out best of 270 settings (+$90/week); a minimum market age lost money. Markets that fall out of the picks have their orders cancelled; if we hold shares there, the
bot keeps quoting only the sell side until they are gone. Results are in `state/scanner.json` and the panel's **Scanner** tab.
Set `AUTO_MARKETS=false` to quote the markets in `markets.json` instead.

**Thin books are skipped.** A market needs at least `MIN_BOOK_DEPTH` ($250) of orders within 5c of the mid on both
sides together; in past data this floor cost about 3% of the top picks' estimated rewards ($500 would cost 56%).
`MIN_VOLUME_24H` (off by default) also skips markets trading less than that many dollars a day; at $100 it would drop
the current top pick. Skipped markets show "thin book" or "little trading" in the Scanner tab.

Polymarket's list of rewarded markets can lag a pool change. Before picking a market the scanner reads the pool from
the market's own page, the same number the bot checks, and skips it if the pool is now under `MIN_DAILY_RATE`. If a
picked market still can't be quoted (pool cut, closed, ending soon), the bot logs "Replaced", leaves it out of scans
for an hour and scans again straight away, so its slot doesn't sit empty until the next scheduled scan.

### Go / no-go after 7 days
Scale up only if rewards earned minus fill losses is positive and real rewards are a fair share of the bot's `est_reward_day`
(about 51% on Dec 3, one day of data).
The share estimate is rough: it only sees aggregated price levels, so it likely overstates our share.

### Watch mode (v1.65)
**Watch…** in the panel's top bar runs the bot on the real markets without placing any order. It uses public data only: no
wallet, no keys, and it runs apart from the live bot. Two copies run side by side, "today's rules" (whatever Rules and the
boxes say) and "strict" (the same, plus 1-day ROI 100%+ and markets at least 72 h old), each with its own pretend bankroll.

- A pretend order fills when a public trade reaches its price while it was up, for at most that trade's size. Market
  sells (hedge, position stop) walk the real order book.
- Rewards are the bot's estimate x 0.9, what Polymarket really paid of it on Dec 3-18. They are an estimate, not money.
- The bankroll stays the same whatever the copies win or lose, and the account stop-loss doesn't apply.
- It keeps running when the panel closes, not when the PC restarts: press Start watching again and the numbers go on. New
  rules count from the next Start watching; **Start over…** sets the numbers to zero (old files stay in `watch\old-...`).
- Files: `watch\summary.json`, `watch\today\` and `watch\strict\`. From source: `python -m rewards_bot.watch`.

## Disclaimer

Trading on prediction markets carries financial risk. This project is experimental and comes with no guarantees.
Check that using Polymarket is allowed where you run the bot.


### v1.63 (Dec 16)
- Price history now comes from the data API (`/v2/prices-history`). Polymarket retired CLOB's `/prices-history`
  (HTTP 410), which had silently turned off the scanner's 1 h swing / pump filters and blinded the bot's swing / pump
  pauses for the first hour after each pick (452 `history_error` events Dec 12-16).
- Hedge after 60 min by default, a 30-minute passive exit at the best ask before any market sell, and a Hedge after box
  that takes any number.

### v1.64 (Dec 17)
- Box-office markets (`box office`, `weekend gross`, `opening weekend`) are on the built-in avoid list. Dec 16: a Hunger Games
  weekend box-office YES bought at 0.27 swung 0.15-0.65 and was sold at 0.07 (-$8.60, most of the day's loss). A Rules list
  saved unchanged from the old built-in one picks up the new terms; a list edited by hand is kept as it is.

### v1.65 (Dec 22)
- **False stop-losses fixed.** All 5 stops from Dec 3 to Dec 18 fired seconds after a buy: the cash was gone, but Polymarket's
  positions feed didn't show the shares yet, so the purchase counted as a loss (Dec 18: -$21.89 read, -$14.06 real, limit
  $20.43). A buy that just filled now counts at cost until its shares show up (3 min at most), and the P&L has to stay past
  the limit for 15 s before the bot stops. No new buys while it waits (`stop_loss_confirming` in the event log).
- **Watch mode**, see above.
- **Hedge:** when nobody bids at the lowest price the bot may sell at, it keeps the resting sell and waits
  (`hedge_waiting`) instead of cancelling and re-sending a market sell that can't fill (Dec 18: about 40 times in 80 min).
