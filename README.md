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
   In paper mode a cancelled order can still be filled by a trade that happened before the cancel and showed up late in
   the trade feed, as it would on the exchange.
5. **Budget:** buy orders never exceed `MAX_MARKET_USD` per market, and total buy orders stay under `BANKROLL - RESERVE`.
   It never buys a token priced above `MAX_BUY_PRICE` (0.90); in a backtest those fills lost the most (about 5c per share).
6. **Stop-loss:** marked equity (cash + positions at mid, rewards excluded) is compared with the value at the first live run;
   at `-MAX_LOSS` ($10) it cancels everything, writes `stopped` to `state/state.json` and exits. It won't restart until you delete
   that file.
7. **Self-expiring orders:** every order is GTD and expires about 5 min after posting (`ORDER_TTL_S`) unless the bot renews
   it, so a crashed bot or a sleeping PC can't leave stale orders on the book. (The paper run on Dec 2 lost $6.50 when an order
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
  installs the packages by itself (a minute or two). Pick the **Mode** first (paper trading, dry run, or live
  with the keys in `.env`; live asks for confirmation) and how long to **Run for** (until Stop, 1 h, 6 h, 24 h, 3 or 7 days).
- **Pause / Resume**: pausing cancels every open order and stops quoting, but the bot keeps running and the stop-loss keeps
  watching any positions. Resume quotes again within a second.
- **Stop**: shuts the bot down cleanly (in live mode it cancels all orders on the way out).
- P&L cards: equity, trading P&L, rewards (paid in live, estimated in paper), total P&L, **Open positions** (how many
  positions we hold, what they are worth at the mid and their P&L against the buy price), and how much room is left
  before the `MAX_LOSS` stop-loss. Reward estimates are shown as the bot computes them (no 25% cut since v1.26).
- Tabs for **Markets** (quoting / skipped / pulled and why, mid, position, our orders, estimated share, **Est. $/day** and **Open P&L**,
  the P&L of the shares we hold there at the mid), **Fills**, and an **Event log**. Everything refreshes every second from the files in `state/`.
- **Changing settings while it runs:** Run for, Bankroll, Stop-loss, Position stop, Hedge after and Back off stay editable while the bot
  runs. A second after the last change the panel hands them to the bot, which applies them at once (re-sizing its
  orders) and logs "Settings changed" with old -> new values, or "Settings NOT applied" and why. Run for counts from
  the moment of the change. Only the mode needs a restart.
- **Reset session…**, **Open folder** and **Open log** sit in the top bar next to Update… and act on the open tab.
- **Reset session…** (when stopped) moves `state/` to `state_archive/<date>/` so the next run starts from zero, e.g. after the
  stop-loss fired or when the bankroll changed. Archived sessions still count in the Results tab.
- **Trade history** tab (after Scanner): every buy matched with what closed it, first in first out: a sale (the bot's
  resting sell, the hedge, the kill switch, a position stop, or outside the bot: by hand or while it was off), a
  Yes+No merge, or the market resolving, with the hold time and P&L, plus what is still held. Live reads Polymarket's
  own record of the wallet (its public address is saved in `live\wallet.json` when the live bot starts; no keys),
  so it is right even for trades made outside the bot; paper uses the paper fills. It reloads every minute, also
  while the bot is stopped. The **Fills** tab's **Now** column says what became of each buy, and when the bot is
  stopped the Open positions card shows what the wallet holds now.
- Market names open their Polymarket page on a click; right-click (or Ctrl+C on selected rows) copies the link.
- The **Markets** tab shows each market's **Order cost** (shares x price of our open orders) and **Min order**: the
  fewest shares that earn rewards there and what they cost on the cheaper side.
- The **Scanner** tab shows each candidate's **Min cost**, and in orange the best pools it left out because their
  minimum order costs more than one market's share of the bankroll, with what a minimum order there would earn.
- A **Results** tab adds up every session of each bot (current and archived): run time, trading P&L, rewards (paid, or
  estimated in paper), total, ROI, $/hour, fills, and sessions won / lost. The old $500 paper bot is not
  included.

**Two tabs: Live and Paper.** Both run the same code with the same settings, side by side:

| Tab | Folder | Mode |
|---|---|---|
| **Live** (first) | `live\` | real money only (see Live trading) |
| **Paper** | `paper\` | paper trading only, no money |

Each tab has its own **Bankroll** and **Stop-loss** boxes (type any amount, and `10%` or a dollar amount), so you can
run the paper bot with the same amount as the live one and compare. Each tab has its own Start / Pause / Stop, cards and
Markets / Fills / Scanner / Event log, and only sees and stops its own process. A setting can be changed per tab with a
`BOTpaper_` or `BOTlive_` line in `.env`, e.g. `BOTpaper_LOOP_S=30`.

The $100 and $500 tabs were removed in v1.17. Their files stay where they were (`state\` next to the exe and
`paper-500\`). If one of those bots is still running, a note at the top of the window says so and **Stop them** ends it.

Closing the window asks whether to keep the bot running. Re-open the panel any time and it picks the bot back up, including
one started with `start_paper.bat` (shown as "started outside the panel"; its numbers are live and Stop ends it).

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

### Running in Docker, through Mullvad (Gluetun)

`docker-compose.yml` runs the bot headless (no control panel) in a container whose only network is a
[Gluetun](https://github.com/qdm12/gluetun) container connected to Mullvad over WireGuard.

- **Kill switch:** the bot containers use `network_mode: service:gluetun`, so they have no network of their own.
  Gluetun's firewall lets nothing out except the WireGuard tunnel: if the tunnel drops, the bot loses the internet
  instead of falling back to your normal connection. The bot only starts once Gluetun reports the tunnel healthy, and
  restarts with it.
- **Secrets** stay in `.env` (ignored by git and by the Docker build). It is mounted read-only into the bot, so the keys
  are not baked into the image or shown by `docker inspect`.
- **Location check:** the live bot still asks Polymarket whether trading is allowed, and now Polymarket sees the
  Mullvad exit. Set `MULLVAD_COUNTRIES` to a country where Polymarket allows trading (see
  [geoblocking](https://docs.polymarket.com/polymarket-learn/FAQ/geoblocking)); Polymarket's terms don't allow using a
  VPN to trade from a restricted country, and accounts that do can be frozen.

Setup (Windows: install Docker Desktop with the WSL 2 backend; Linux: Docker Engine with the compose plugin):

1. In your Mullvad account open **WireGuard configuration**, generate a key and download one Linux config file.
2. In `.env` (copy of `.env.example`) set `MULLVAD_WG_PRIVATE_KEY` (the file's `PrivateKey`),
   `MULLVAD_WG_ADDRESSES` (its IPv4 `Address`, e.g. `10.64.12.34/32`), `MULLVAD_COUNTRIES` (e.g. `Netherlands`) and
   optionally `MULLVAD_CITIES`. Write no comments after these values.
3. Start it:

```bash
docker compose up -d paper                     # VPN + paper bot (no money)
docker compose logs -f gluetun paper           # Gluetun prints the public IP and country once connected
docker compose --profile live up -d live       # VPN + live bot (real money, keys in .env)
docker compose exec live python -m rewards_bot.bot status
docker compose stop live                       # cancels all orders, then exits (30 s allowed)
```

Each bot writes the same files as before to `docker-data/paper/state/` and `docker-data/live/state/` on your PC.
Pause / Stop work through files there too: create `bot.pause` (delete it to resume) or `bot.stop`. The control panel
doesn't show these bots; it only manages the ones it starts itself. Don't run the Docker live bot and the panel's Live
tab at the same time: two live bots on one wallet cancel each other's orders. After an update, rebuild with
`docker compose build` and start again.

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
optimistic: on Dec 3 Polymarket paid about half of the bot's estimate for the live run ($0.59 of $1.15).

### Live trading (Live tab)

Live trading is only offered in the panel's **Live** tab, and its files are in `live\`. That tab always trades real
money (paper tests run in the other tabs), and Start begins right away without a confirmation box. Pick how much the bot
may use in its **Bankroll** box: **Whole balance** (the bot reads your Polymarket cash when it starts) or any amount you
type, e.g. `30`. In the **Stop-loss** box type a share of the bankroll (`10%`, the default) or a dollar amount (`3`).
The rest scales with the bankroll: about 4% (at least $1) is kept back and the rest is split over 4 markets. For $25
that is $1 reserve, 4 x $6 and, at 10%, a stop at -$2.50. At about $6 a market the
bot can only afford one side of the book (a 20-share bid on the cheaper token), which earns about a third of a two-sided
quote's reward, so the scanner only picks markets where that side fits. Only one tab can trade live, because two live
bots on one wallet would cancel each other's orders.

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
for 30 minutes. Both tabs have the box, so the paper bot can try a rule next to the live one. In a backtest of 4,509
real maker fills over 7 days (24 h window, exits at entry + 1c), every stop lowered the average result: no stop
-0.52c a share, 5c stop -1.34c, 10c -1.50c, 30% -1.27c, 50% -1.02c. A 5c stop cut the bad tail (worst 1% of fills
-18c instead of -26c) but not the worst case (-42c), because prices that crash usually gap past the stop. Most dips
against a maker bounce back, and the stop sells them at the low.

**Hedge after a fill** (default 3 min): a filled token is first offered for sale at entry + 1c or better. If it is
still held after the **Hedge after** time (off, 1, 3, 5 minutes or any number), the bot cancels that market's orders and
sells it at the best bid ("Hedge after fill" and "Hedge: market sell" in the Event log). In a backtest of the same
4,509 fills, holding averaged -0.52c a share (worst 1% -26c), selling at market right away -0.34c (worst 1% -12c), and
resting at +1c for a minute then selling -0.30c (worst 1% -13c). The backtest ignores book depth. Set it with
`HEDGE_AFTER_MIN` (0 = off) or the box, which also works while the bot runs.

**Live feed (websocket, v1.27).** The bot follows Polymarket's websocket feeds while it runs (`STREAM=false` turns
them off). They only read; orders still go through the REST API.
- *Prices:* the book of every token we quote is pushed to the bot as it changes. If a quoted market's mid moves 3c or
  more within 60 s (the jump guard), its orders are cancelled at once and it pauses 10 min. If the mid moves one tick or
  more from where our quotes were made, the bot re-quotes around the new mid (at most every `STREAM_REQUOTE_S`, 2 s).
- *Our fills (live only):* the user feed, signed in with the API key the bot already has, reports our trades the moment
  they match. The bot logs "Fill (live feed)", cancels the unfilled rest of that order, blocks new buys in that market
  until the positions feed shows the shares, and starts the Hedge after timer from the fill time.
- *Hedge:* when the hedge time comes the bot runs a cycle at once, reads the book and sells at market (live: a
  fill-and-kill sell into the bids).
- If a feed drops it reconnects by itself ("Live feed" in the Event log) and the 2 s REST check covers the gap.

**Back off** (default off): quote this many ticks behind the best bid and ask (`BACK_TICKS`), never outside the
market's max spread. Fewer fills, but rewards fall faster: on Dec 3 books one tick back kept about 52-57% of the
estimated rewards (70-77% on ±6.5c markets), two ticks about 20-26%, while fills in 7 days of trades fell from 7.2
to 4.5 a market-day at 1c back and 2.6 at 2c.

**No averaging down.** Once the bot holds shares of a token it only offers them for sale (at entry + 1c or better) and
never bids for more of that token, so one market holds at most one fill per side. Buying the other token of the same
market is still allowed, since a Yes+No pair is worth $1. (Before v1.25 a market could keep buying until its budget
was used, e.g. 20 G2 Yes at 13c and then 20 more at 10c.)

**Money split by reward pool.** **Max markets** (default 4, no upper limit) sets how many markets the scanner picks. Markets where we still hold shares from an earlier pick are sold off on top of that (shown as "Selling held shares, no buys" and "selling N held" in the title); they place no buy orders. Each pick first
gets what its minimum order costs, then the rest of the bankroll is shared in proportion to the markets' reward pools
($/day), and orders grow to use it (bigger orders earn a bigger share of the pool). `SIZE_BY_POOL=false` goes back to
minimum-size orders and an equal split. All the boxes (Run for, Bankroll, Stop-loss, Position stop, Max markets, Hedge after, Back off) are
saved as the defaults for next time on every change, and updates keep them (`panel_settings.json`).

Live trading keeps every paper-test rule: the jump guard, selling filled shares at entry + 1c or better, no buys
above 0.90, the share cap, and the stop-loss.

Other commands: `python -m rewards_bot.bot scan` ranks live rewarded markets by estimated $/day for a ~$50 two-sided quote.

### Market scanner (picks the markets)

With `AUTO_MARKETS=true` (the default) the bot chooses its own markets instead of `markets.json`. When it starts and every
`SCAN_EVERY_MIN` minutes (20) it pulls the ~1,000 highest-paying rewarded markets, drops the ones that don't fit (pool below
`MIN_DAILY_RATE`, a minimum-size quote costs more than `MAX_MARKET_USD`, ends within `SCAN_MIN_DAYS_TO_END` days, price near 0
or 1, moved more than `SCAN_MAX_DAY_MOVE` in a day, weather / sports / short-term crypto / one-day event markets), reads the
order books of the top 250, skips books wider than `SCAN_MAX_SPREAD` (3c), estimates our share and $/day at the minimum size
counting the share as at most `SCAN_MAX_SHARE` (50%), and picks the best until `MAX_MARKETS` (4) or
`BANKROLL - RESERVE` is used up. Markets that fall out of the picks have their orders cancelled; if we hold shares there, the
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

## Disclaimer

Trading on prediction markets carries financial risk. This project is experimental and comes with no guarantees.
Check that using Polymarket is allowed where you run the bot.
