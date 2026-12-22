"""Watch mode (v1.65): what would the bot have earned? No orders, no keys, no wallet.

    python -m rewards_bot.watch

Two copies of the bot run side by side on live public data: "today" with the rules as they are set now, and
"strict" with the same rules but 1-day ROI 100%+ and markets at least 72 h old. Each runs the bot's own
code (scanner, sizing, pauses, fill-risk rule, exit sells, hedge, big-drop hold) against simulated orders:

- a resting order fills when a public trade reaches its price while it was up, for at most that trade's
  size (as in the Dec 22 replay, which gave 0.32 fills per hour where the live bot had 0.26);
- a market sell walks the real order book;
- rewards are the bot's own estimate x 0.9 (what Polymarket really paid of it, Dec 3-18).

Each copy always works with the same bankroll, so the two stay comparable whatever they win or lose, and
the account stop-loss doesn't apply. Results go to watch/summary.json, which the panel's Watch window shows.
"""
from __future__ import annotations

import dataclasses
import json
import os
import signal
import time
from pathlib import Path

from . import config as config_mod
from . import polymarket as pm
from .bot import BOT_VERSION, Bot, Logger, now_iso
from .strategy import FILL_RISK_HAIRCUT, Book

STRICT = {"min_day_roi": 1.0, "min_age_h": 72.0}
VARIANTS = (("today", "Today's rules", {}), ("strict", "Strict: ROI 100%+, 72 h+ old", STRICT))
TRADES_EVERY_S = 10        # read a market's public trades at most this often
TRADES_LAG_S = 180         # a trade can reach the public list this long after it happened
MAX_TICK_S = 60            # a longer gap between cycles (PC asleep) earns nothing
SETTLE_AFTER_S = 6 * 3600   # a held market closed and without prices this long: count it as sold at its last price
SCAN_EVERY_MIN = 1.0       # two scanners run side by side: at most one scan a minute each


class QuietLogger(Logger):
    """events.jsonl only (no console), without the per-cycle quote lines (about 15 MB a day)."""

    def event(self, kind: str, **kw):
        if kind == "quote":
            return
        with self.lock, open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now_iso(), "event": kind, **kw}) + "\n")


class WatchBot(Bot):
    """The bot with its wallet and order book replaced by a simulation. `client` stays None, so nothing
    in the base class can reach Polymarket's trading API."""

    simulated = True

    def __init__(self, cfg: config_mod.Config):
        if not cfg.dry_run:
            raise ValueError("watch mode never trades: it needs dry_run")
        super().__init__(cfg)
        self.log = QuietLogger(cfg.state_dir)
        w = self.state.data.get("watch") or {}
        self.sim_pos: dict[str, dict] = w.get("positions") or {}    # token -> {size, avg, cid, slug, name, mark}
        self.totals: dict = {"started": time.time(), "secs": 0.0, "quoted_secs": 0.0, "rewards": 0.0,
                             "buys": 0, "closed_pnl": 0.0, **(w.get("totals") or {})}
        self.sim_orders: dict[str, dict] = {}    # id -> {cid, token, side, price, size, left, posted, ended}
        self.seen_trades: dict[str, dict] = {}   # cid -> trade key -> when read
        self.last_trades: dict[str, float] = {}
        self.raw_books: dict[str, Book] = {}     # cid -> the real book, without our simulated orders
        self.sim_n = 0
        self.last_cycle = 0.0
        market_tick = self.data.market_tick

        def tick(slug, secs, state, *a, **kw):
            if 0 < secs <= MAX_TICK_S and state in ("one", "two"):
                self.totals["quoted_secs"] += secs
                self.totals["rewards"] += kw.get("est_day", 0.0) * secs / 86400 * FILL_RISK_HAIRCUT
            return market_tick(slug, secs, state, *a, **kw)
        self.data.market_tick = tick

    # ----- the simulated wallet -----
    def cash(self) -> float:
        """The same bankroll every day, minus what the shares held cost."""
        return self.cfg.bankroll - sum(p["size"] * p["avg"] for p in self.sim_pos.values())

    def positions(self) -> dict[str, float]:
        self.entry = {t: p["avg"] for t, p in self.sim_pos.items()}
        return {t: p["size"] for t, p in self.sim_pos.items()}

    def run_scan(self):
        self.start_scan()          # always in the background: the other copy must not wait for it

    def read_book(self, info: pm.MarketInfo) -> Book:
        """The real book plus our simulated orders. Live, the book has our own orders in it, and the x 0.9
        on the reward estimate was measured that way."""
        raw = super().read_book(info)
        self.raw_books[info.condition_id] = raw
        bids, asks = dict(raw.bids), dict(raw.asks)
        now = time.time()
        for o in self.sim_orders.values():
            if o["cid"] != info.condition_id or self.end_of(o) <= now:
                continue
            yes = o["token"] == info.yes_token
            side = bids if yes == (o["side"] == "BUY") else asks
            px = round(o["price"] if yes else 1 - o["price"], 6)
            side[px] = side.get(px, 0.0) + o["left"]
        return Book(bids=sorted(bids.items(), reverse=True), asks=sorted(asks.items()))

    # ----- simulated orders -----
    def open_orders(self, condition_id: str) -> list[dict]:
        now = time.time()
        return [{"id": i, "asset_id": o["token"], "side": o["side"], "price": o["price"], "original_size": o["size"],
                 "size_matched": o["size"] - o["left"], "expiration": o["expires"]}
                for i, o in self.sim_orders.items()
                if o["cid"] == condition_id and self.end_of(o) > now]

    @staticmethod
    def end_of(o: dict) -> float:
        return min(o["ended"] or float("inf"), o["expires"] or float("inf"))

    def post(self, info: pm.MarketInfo, q, ttl: float | None = None, post_only: bool = True) -> str | None:
        ttl = self.cfg.order_ttl_s if ttl is None else ttl
        now = time.time()
        self.sim_n += 1
        oid = f"watch-{int(now * 1000)}-{self.sim_n}"
        self.sim_orders[oid] = {"cid": info.condition_id, "token": info.yes_token if q.token == "YES" else info.no_token,
                                "side": q.side, "price": q.price, "size": q.size, "left": q.size,
                                "posted": now, "ended": 0.0, "expires": now + ttl + 60 if ttl > 0 else 0}
        return oid

    def cancel(self, ids: list[str]):
        for oid in ids:
            o = self.sim_orders.get(oid)
            if o and not o["ended"]:
                o["ended"] = time.time()
            self.my_orders.pop(oid, None)

    def cancel_all(self):
        self.cancel(list(self.sim_orders))

    def check_buy_fills(self, cid, open_orders, pos, info) -> bool:
        return False               # simulated shares show up at once: nothing to wait for

    # ----- fills -----
    def match_trades(self):
        """Fill the orders that public trades reached while they were up."""
        now = time.time()
        self.sim_orders = {i: o for i, o in self.sim_orders.items() if self.end_of(o) > now - TRADES_LAG_S}
        for cid in {o["cid"] for o in self.sim_orders.values()}:
            info = self.infos.get(cid)
            if info is None or now - self.last_trades.get(cid, 0) < TRADES_EVERY_S:
                continue
            self.last_trades[cid] = now
            try:
                rows = pm.recent_trades(cid, since=now - TRADES_LAG_S - TRADES_EVERY_S, max_pages=2)
            except Exception as e:
                self.log.event("trades_error", market=info.slug, error=str(e)[:160])
                continue
            seen = {k: t for k, t in self.seen_trades.get(cid, {}).items() if now - t < 3600}
            self.seen_trades[cid] = seen
            for t in sorted(rows, key=lambda t: t["timestamp"]):
                key = (t.get("transaction_hash"), t["token_id"], t["side"], str(t["price"]), str(t["size"]), t["timestamp"])
                if key in seen:
                    continue
                seen[key] = now
                self.apply_trade(info, t)

    def apply_trade(self, info: pm.MarketInfo, t: dict):
        """One taker trade against our orders in its market. A taker buy of one token at p also hits
        bids on the other one at 1 - p (the two books are mirrors)."""
        ts, price, left = float(t["timestamp"]), float(t["price"]), float(t["size"])
        other = {info.yes_token: info.no_token, info.no_token: info.yes_token}
        if t["token_id"] not in other:
            return
        sell = str(t["side"]).upper() == "SELL"
        for o in self.sim_orders.values():
            if o["cid"] != info.condition_id or o["left"] < 0.01 or not o["posted"] <= ts < self.end_of(o):
                continue
            same = o["token"] == t["token_id"]
            px = price if same else 1 - price
            hits_bids = sell == same               # this trade sells o's token (or buys the other one)
            if o["side"] == "BUY":
                if not hits_bids or px > o["price"] + 1e-6 or o["token"] in self.sim_pos:
                    continue
            elif hits_bids or px < o["price"] - 1e-6 or o["token"] not in self.sim_pos:
                continue
            n = min(o["left"], left)
            if o["side"] == "SELL":
                n = min(n, self.sim_pos[o["token"]]["size"])
            left -= n
            o["left"] -= n
            if o["side"] == "BUY" or o["left"] < 0.01:      # like the live bot: the rest of a buy is cancelled
                o["ended"], o["left"] = min(self.end_of(o), time.time()), 0.0
            self.fill(info, o["token"], o["side"], n, o["price"], ts)
            if left < 0.01:
                return

    def fill(self, info: pm.MarketInfo, token: str, side: str, size: float, price: float, ts: float, how: str = "resting"):
        name = "YES" if token == info.yes_token else "NO"
        self.fill_px[token] = (time.time(), side, price)
        pnl = None
        if side == "BUY":
            self.sim_pos[token] = {"size": size, "avg": price, "cid": info.condition_id, "slug": info.slug,
                                   "name": name, "mark": price}
            self.fill_time[token] = ts
            self.totals["buys"] += 1
        else:
            p = self.sim_pos[token]
            pnl = (price - p["avg"]) * size
            self.totals["closed_pnl"] += pnl
            p["size"] -= size
            if p["size"] < 0.01:
                self.sim_pos.pop(token)
        self.log.event("fill", market=info.slug, token=name, side=side, size=round(size, 4), price=round(price, 4),
                       how=how, **({"pnl": round(pnl, 4)} if pnl is not None else {}))

    def kill_sell(self, r: dict, protocols: dict, event: str = "kill_sell", floor: float | None = None) -> bool:
        """A simulated market sell: walks the real bids read this cycle, down to `floor`."""
        cid, token = r["condition_id"], r["token_id"]
        info, book, held = self.infos.get(cid), self.raw_books.get(cid), self.sim_pos.get(token)
        if info is None or book is None or held is None:
            return False
        bids = book.bids if token == info.yes_token else [(round(1 - p, 6), s) for p, s in book.asks]
        left, usd = held["size"], 0.0
        for p, s in bids:
            if left < 0.01 or p < (floor or 0) - 1e-9:
                break
            n = min(left, s)
            usd += n * p
            left -= n
        sold = held["size"] - left
        if sold < 0.01:
            return False
        self.fill(info, token, "SELL", sold, usd / sold, time.time(), how=event)
        return True

    # ----- the cycle -----
    def cycle(self):
        now = time.time()
        gap, self.last_cycle = now - self.last_cycle, now
        if gap <= MAX_TICK_S:
            self.totals["secs"] += gap
        try:
            self.match_trades()
            self.step()
            self.last_error = ""
        except Exception as e:
            self.last_error = repr(e)[:200]
            self.log.event("step_error", error=repr(e)[:300])
        self.mark_positions(now)
        self.state.data["watch"] = {"positions": self.sim_pos, "totals": self.totals}
        self.state.save()

    def mark_positions(self, now: float):
        """Value the shares held at the mid. A market that closed has no book: after SETTLE_AFTER_S its
        shares count as sold at their last price (live, the wallet redeems them)."""
        for token, p in list(self.sim_pos.items()):
            book, info = self.last_books.get(p["cid"]), self.infos.get(p["cid"])
            if book is not None and book.mid is not None:
                p["mark"] = book.mid if p["name"] == "YES" else 1 - book.mid
                p.pop("closed_since", None)
            elif info is not None and not info.accepting_orders:
                if now - p.setdefault("closed_since", now) >= SETTLE_AFTER_S:
                    self.fill(info, token, "SELL", p["size"], p["mark"], now, how="settled")

    def summary(self) -> dict:
        t = self.totals
        held = sum((p["mark"] - p["avg"]) * p["size"] for p in self.sim_pos.values())
        net = t["rewards"] + t["closed_pnl"] + held
        quoted_h = t["quoted_secs"] / 3600
        return {"started": t["started"], "hours": round(t["secs"] / 3600, 2), "quoted_h": round(quoted_h, 2),
                "rewards": round(t["rewards"], 2), "buys": t["buys"], "closed_pnl": round(t["closed_pnl"], 2),
                "held": len(self.sim_pos), "held_pnl": round(held, 2), "net": round(net, 2),
                "net_per_h": round(net / quoted_h, 3) if quoted_h >= 1 else None,
                "net_per_day": round(net / t["secs"] * 86400, 2) if t["secs"] >= 86400 else None,
                "quoting": [self.infos[c].slug for c in self.quoting if c in self.infos], "error": self.last_error}


def variant_config(base: config_mod.Config, folder: Path, key: str, changes: dict) -> config_mod.Config:
    """One copy's settings: never live, no keys, its own files under watch/<key>/."""
    changes = {k: max(v, getattr(base, k)) for k, v in changes.items()}      # never looser than the rules set now
    return dataclasses.replace(base, dry_run=True, private_key="", funder="", api_key="", api_secret="", api_passphrase="",
                               stream=False, auto_markets=True, state_dir=folder / key / "state",
                               scan_every_min=max(base.scan_every_min, SCAN_EVERY_MIN), **changes)


def write_json(path: Path, data: dict):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:                    # Windows: the panel is reading it right now
        pass


def run(folder: Path, base: config_mod.Config):
    folder.mkdir(parents=True, exist_ok=True)
    stop_file = folder / "watch.stop"
    stop_file.unlink(missing_ok=True)
    bots = [(key, title, WatchBot(variant_config(base, folder, key, ch))) for key, title, ch in VARIANTS]
    running = [True]

    def _stop(*_):
        running[0] = False
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    def save(state: str):
        write_json(folder / "summary.json", {
            "state": state, "pid": os.getpid(), "updated": time.time(), "version": BOT_VERSION,
            "bankroll": base.bankroll, "max_markets": base.max_markets,
            "variants": [{"key": k, "title": t, **b.summary()} for k, t, b in bots]})
    save("running")
    while running[0] and not stop_file.exists():
        t0 = time.time()
        for _key, _title, b in bots:
            b.cycle()
        save("running")
        while running[0] and not stop_file.exists() and time.time() < t0 + max(1.0, base.loop_s):
            time.sleep(0.25)
    save("stopped")
    stop_file.unlink(missing_ok=True)


def main():
    for k in ("PRIVATE_KEY", "FUNDER_ADDRESS", "CLOB_API_KEY", "CLOB_SECRET", "CLOB_PASSPHRASE"):
        os.environ[k] = ""         # set before .env is read, so the wallet's keys never get into this process
    bankroll = float(os.getenv("WATCH_BANKROLL") or 25)
    markets = int(float(os.getenv("MAX_MARKETS") or 4))
    size = config_mod.live_sizing(bankroll, markets)
    os.environ.update(DRY_RUN="true", MODE="", STOP_LOSS="", BANKROLL=str(size["bankroll"]), RESERVE=str(size["reserve"]),
                      MAX_MARKET_USD=str(size["max_market_usd"]), MAX_MARKETS=str(markets))
    run(Path(os.getenv("WATCH_DIR") or "watch"), config_mod.load())


if __name__ == "__main__":
    main()
