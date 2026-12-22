"""Liquidity-rewards quoting bot.

Usage:
  python -m rewards_bot.bot run          # quote the markets in markets.json (DRY_RUN=true by default)
  python -m rewards_bot.bot scan         # rank live rewarded markets for our order size
  python -m rewards_bot.bot status       # balance, positions, open orders, rewards earned
  python -m rewards_bot.bot cancel-all   # kill switch: cancel every open order
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import config as config_mod
from . import polymarket as pm
from . import history
from . import scanner
from .datalog import DataLog
from .strategy import (Book, JumpGuard, Quote, QuoteSettings, RewardParams, desired_quotes, diff_orders, sides_info,
                       fill_risk_pick,
                       fit_exit_depth,
                       estimate_share, exit_depth, level_sizes, our_q, walk_price)


INFO_EVERY_S = 60          # re-read the picked markets' details (pool, tick, end date); v1.52: was 300
REWARDS_EVERY_S = 60       # read rewards earned this often (2 calls; far under the rate limits)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Logger:
    def __init__(self, state_dir: Path):
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()              # the background scan logs too (v1.52)

    def event(self, kind: str, **kw):
        line = {"ts": now_iso(), "event": kind, **kw}
        with self.lock:
            print(json.dumps(line), flush=True)
            with open(self.dir / "events.jsonl", "a") as f:
                f.write(json.dumps(line) + "\n")

    def row(self, name: str, row: dict):
        path = self.dir / name
        new = not path.exists()
        with open(path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)


class State:
    """Persists the starting equity so a restart does not reset the stop-loss."""

    def __init__(self, state_dir: Path):
        self.path = state_dir / "state.json"
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self):
        self.path.write_text(json.dumps(self.data, indent=2))

    @property
    def stopped(self) -> bool:
        return bool(self.data.get("stopped"))


class Bot:
    def __init__(self, cfg: config_mod.Config):
        self.cfg = cfg
        self.log = Logger(cfg.state_dir)
        self.state = State(cfg.state_dir)
        self.client = None                         # live mode: created by live_preflight()
        self.last_step: float | None = None
        self.settings = QuoteSettings(back_ticks=cfg.back_ticks, size_mult=cfg.size_mult,
                                      max_market_usd=cfg.max_market_usd, max_buy_price=cfg.max_buy_price,
                                      min_buy_price=cfg.min_buy_price,
                                      exit_edge=cfg.exit_edge)
        self.entry: dict[str, float] = {}         # token_id -> average buy price of shares held
        self.wallet_rows: list[dict] = []         # live: the wallet's positions from the last read
        self.guards: dict[str, JumpGuard] = {}
        self.quoting: set[str] = set()            # markets with buy quotes out after the last cycle
        self.last_fast = 0.0
        self.skip_reason: dict[str, str] = {}
        self.infos: dict[str, pm.MarketInfo] = {}
        self.last_info = 0.0
        self.last_scan = 0.0
        self.picks: list[str] = []
        self.exiting: set[str] = set()
        self.scan_thread: threading.Thread | None = None
        self.scan_result: dict | None = None      # a background scan's result, applied by refresh_infos
        self.budgets: dict[str, float] = {}       # market -> its share of the money (by est. $/day per $, max 40% each)
        self.slot_fills: set[str] = set()         # picked only to fill an empty slot: minimum over MAX_MARKET_USD
        self.excluded: dict[str, float] = {}      # picks the bot can't quote -> left out of scans until
        # market -> no buying there until (after a position stop or hedge). v1.60: kept in state.json, so a
        # restart doesn't lift it (Dec 10: hedged out of OpenAI-Broadcom at 02:21, bid again minutes later)
        self.pos_stop_until: dict[str, float] = {k: float(v) for k, v in
                                                 (self.state.data.get("pos_stop_until") or {}).items()
                                                 if float(v) > time.time()}
        # v1.60: "cid|token id" -> no buys on that token until (Cancel in the panel's Orders tab)
        self.no_buy_until: dict[str, float] = {k: float(v) for k, v in
                                               (self.state.data.get("no_buy_until") or {}).items()
                                               if float(v) > time.time()}
        self.pos_stop_fired: dict[str, float] = {}    # token -> when its position stop last sold
        # token -> when the bot first saw shares held; kept in state.json so a restart doesn't start
        # the hedge timer again (Dec 4: positions held 18 min across restarts)
        self.held_since: dict[str, float] = {k: float(v) for k, v in
                                             (self.state.data.get("held_since") or {}).items()}
        self.fill_time: dict[str, float] = {}         # token -> when the live feed saw our last buy fill
        self.quoted_mid: dict[str, float] = {}        # cid -> the mid our current quotes were made from
        self.mid_hist: dict[str, list] = {}           # cid -> [(time, mid)] over the last hour (swing pause)
        self.last_pos: dict[str, float] = {}
        self.feed = None                              # stream.Feed while running with STREAM on
        self.orders_synced: dict[str, float] = {}     # v1.55: last REST read of a market's open orders
        self.orders_dirty: set[str] = set()           # markets posted / cancelled in since that read
        self.watch_extra: list[str] = []              # v1.55: scanner candidates' tokens for the feed
        self.picked_at: dict[str, float] = {}         # v1.56: when each pick was first picked
        # v1.57: analysis data in <live>/data (fills with markouts, markets per day, scans)
        self.data = DataLog(cfg.state_dir.parent / "data")
        self.last_books: dict[str, Book] = {}          # cid -> this cycle's book (fill context)
        self.last_taker: dict[str, dict] = {}         # token -> the taker order of our last feed fill
        self.scan_rows: dict[str, dict] = {}          # cid -> the scanner's last row for it
        self.slug_of: dict[str, str] = {}             # cid -> slug, for per-market rewards
        self.rewards_markets_seen: dict[str, str] = {}
        self.last_tick = 0.0
        self.bid_tokens: dict[str, set] = {}          # v1.59: cid -> tokens our bids rested on last cycle
        self.last_print_counts: dict[str, list] | None = None
        self.sell_kind: dict[str, tuple] = {}         # token -> (time, event) of the bot's last market sell
        self.last_scoring = 0.0
        self.own_orders: list[dict] = []              # v1.56: our open orders last cycle (scanner leaves them out)
        self.manual_orders: dict[str, dict] = self.load_manual()   # v1.55: placed by hand (panel)
        self.last_rewards = 0.0
        self.reward_seen: dict[str, str] = {}         # day -> last rewards answer logged (log changes only)
        self.payouts: dict[str, float] = {}           # payout tx -> USDC, sent to the wallet this session
        self.hold_logged: set[str] = set()            # tokens kept by the big-drop hold (logged once)
        self.passive_exit: dict[str, float] = {}      # v1.63: token -> when its sell went to the best ask
        self.fill_danger: dict = {}      # v1.61: (cid, token) -> biggest sell of the last hour
        self.fill_pred: dict = {}        # cid -> predicted fill loss $/day of the bids placed
        self.fill_skipped: dict = {}     # cid -> a bid was pulled by the rule this cycle
        self.fill_ahead: dict = {}       # (cid, token) -> queue in front when last decided
        self.fill_risk_state: dict = {}  # (cid, token) -> last fill-risk choice (logged on change)
        self.no_hedge: set[str] = set()               # "slug|YES": held by hand from the panel's Fills tab
        self.blocked: dict[str, dict] = {}            # markets blocked by hand (panel: Avoid this market)
        self.blocked_mtime = None
        self.blocked_logged: set[str] = set()
        self.cash_snaps: list[tuple[float, float]] = []   # (time, cash) at each balance check
        self.last_balance = time.time()               # the start already read the balance
        self.balance_seeded = False
        self.running = True
        # Control files used by control_panel.py (they live in the state dir).
        self.pause_file = cfg.state_dir / "bot.pause"
        self.stop_file = cfg.state_dir / "bot.stop"
        self.kill_file = cfg.state_dir / "bot.kill"        # panel's Kill switch: sell everything now
        self.resume_file = cfg.state_dir / "bot.resume"    # panel's Start after a stop-loss
        self.settings_file = cfg.state_dir / "live_settings.json"   # panel's Apply while running
        self.settings_mtime = None
        self.rules_file = cfg.state_dir / "live_rules.json"         # v1.62: panel's Rules window, Save
        self.rules_mtime = None
        self.status_file = cfg.state_dir / "bot_status.json"
        self.paused = False
        self.started_at = time.time()
        self.cycles = 0
        self.last_error = ""
        self.last_region = 0.0
        self.region_ok = True
        self.refused = False
        self.my_orders: dict[str, dict] = {}   # our resting orders: id -> {cid, side, until, token, price}
        self.fill_px: dict[str, tuple] = {}     # token -> (when, side, price) of our last known fill
        self.markouts: list[tuple] = []          # (due, token, slug, outcome, price, after_s): bid/ask after a fill
        self.buy_hold: dict[str, dict] = {}    # cid -> {since, pos}: a buy filled, wait for it to show
        # v1.65: token -> {base, size, usd, ts}: buys filled that the positions feed doesn't show yet
        self.pending_buys: dict[str, dict] = {}
        self.prev_pos: dict[str, float] = {}   # shares per token one cycle before last_pos
        self.stop_since: float | None = None   # when the P&L first read past the stop-loss limit
        self.hedge_wait: set[str] = set()      # tokens whose market sell waits for a bid (logged once)
        self.held = None              # live: shares per token at the last cycle (fill detection)
        self.held_entry = {}
        self.sig_checked = False      # deposit wallet: signature format checked on Polygon
        self.sig_rejects = 0          # orders Polymarket rejected for their signature, in a row
        if not cfg.dry_run:
            self.live_preflight()

    # ----- live-mode safety checks -----
    def region_check(self) -> tuple[bool | None, str]:
        """(True, "") if Polymarket accepts orders from here, (False, why) if it does not, and
        (None, why) if the check itself failed. Uses Polymarket's own geoblock endpoint."""
        self.last_region = time.time()
        try:
            g = pm.geoblock()
        except Exception as e:
            return None, f"could not reach Polymarket's location check ({type(e).__name__}: {str(e)[:120]})"
        where = "-".join(x for x in (g.get("country"), g.get("region")) if x) or "unknown"
        self.log.event("region_check", blocked=g["blocked"], location=where)   # no IP in the log
        if g["blocked"]:
            return False, (f"Polymarket does not accept orders from this location ({where}). "
                           "Live trading is not available here.")
        return True, ""

    def refuse(self, why: str):
        self.refused = True
        self.last_error = why
        self.log.event("live_refused", why=why)
        self.write_status("crashed", error=why)
        raise SystemExit(why)

    def live_preflight(self):
        """Before the first live order: location allowed, keys work, and there is money to trade."""
        ok, why = self.region_check()
        if not ok:
            self.refuse(why if ok is False else f"Not starting live: {why}")
        if self.cfg.signature_type not in (0, 1, 2, 3):
            self.refuse("SIGNATURE_TYPE in .env must be 0, 1, 2 or 3 (see README, Live trading).")
        short = f"{self.cfg.funder[:6]}…{self.cfg.funder[-4:]}"
        try:
            self.client = pm.make_client(self.cfg)
            cash = self.synced_cash()
        except Exception as e:
            self.refuse(f"Polymarket did not accept the wallet settings in .env: {type(e).__name__}: "
                        f"{str(e)[:200]}")
        killing = getattr(self.cfg, "kill", False)
        if cash < 1 and not killing:
            # Polymarket finds the wallet from the signing key plus SIGNATURE_TYPE. A wrong type
            # points it at another (empty) wallet, so look at the other types before giving up.
            found = self.probe_signature_types()
            if found is not None:
                sig, cash = found
                self.log.event("signature_type_detected", configured=self.cfg.signature_type,
                               detected=sig, cash=round(cash, 2),
                               note=f"set SIGNATURE_TYPE={sig} in .env to skip this check")
                self.cfg.signature_type = sig
                self.client = pm.make_client(self.cfg)
        if cash < 1 and not killing:
            self.refuse(f"Polymarket reports $0 for the account wallet ({short}) with every "
                        "SIGNATURE_TYPE. Check that PRIVATE_KEY is the key of the wallet you sign in to "
                        "polymarket.com with, and FUNDER_ADDRESS is the address in your Polymarket "
                        "profile menu. A deposit can take a few minutes to show.")
        if self.cfg.bankroll_all and not killing:  # "Whole balance": cash + what the shares held are worth
            try:
                held = sum(r["value"] for r in pm.wallet_positions(self.cfg.funder)
                           if not r["redeemable"])
            except Exception as e:
                held = 0.0
                self.log.event("positions_error", error=str(e)[:160])
            for k, v in config_mod.live_sizing(cash + held, self.cfg.max_markets,
                                                        self.cfg.stop_loss or "10%").items():
                setattr(self.cfg, k, v)
            self.settings.max_market_usd = self.cfg.max_market_usd
            self.log.event("bankroll_set", bankroll=self.cfg.bankroll, cash=round(cash, 2),
                           positions=round(held, 2), reserve=self.cfg.reserve,
                           max_market_usd=self.cfg.max_market_usd, max_loss=self.cfg.max_loss,
                           note="whole account balance")
        try:          # the wallet's public address, for the panel's Trade history (no keys)
            (self.cfg.state_dir.parent / "wallet.json").write_text(json.dumps({"address": self.cfg.funder}))
        except OSError:
            pass
        self.log.event("live_ready", cash=round(cash, 2), bankroll=self.cfg.bankroll,
                       signature_type=self.cfg.signature_type, funder=short)

    def synced_cash(self) -> float:
        """Ask Polymarket to refresh its cached balance first (a new deposit can read $0 until
        then), then read it."""
        from py_clob_client_v2 import AssetType, BalanceAllowanceParams
        try:
            self.client.update_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        except Exception as e:
            self.log.event("balance_sync_failed", error=f"{type(e).__name__}: {str(e)[:120]}")
        return self.cash()

    def probe_signature_types(self):
        """(signature_type, cash) of the one other type under which Polymarket sees money, or None."""
        import copy
        hits = []
        for sig in (3, 2, 1, 0):
            if sig == self.cfg.signature_type:
                continue
            cfg = copy.copy(self.cfg)
            cfg.signature_type = sig
            saved = self.client
            try:
                self.client = pm.make_client(cfg)
                cash = self.synced_cash()
            except Exception:
                cash = 0.0
            finally:
                self.client = saved
            self.log.event("signature_type_probe", signature_type=sig, cash=round(cash, 2))
            if cash >= 1:
                hits.append((sig, cash))
        return hits[0] if len(hits) == 1 else None

    def live_region_gate(self) -> bool:
        """Re-check the location every REGION_CHECK_MIN minutes while live. Returns False when
        this cycle must not quote. A blocked answer stops the bot."""
        if self.client is None:
            return True
        due = self.cfg.region_check_min * 60
        if self.region_ok and time.time() - self.last_region < due:
            return True
        if not self.region_ok and time.time() - self.last_region < 60:
            return False
        ok, why = self.region_check()
        if ok:
            if not self.region_ok:
                self.log.event("region_ok", note="location check passes again; quoting resumes")
            self.region_ok = True
            return True
        if self.region_ok:                         # first failure: pull every order
            self.cancel_all()
        self.region_ok = False
        self.last_error = why
        if ok is False:
            self.log.event("live_refused", why=why)
            self.running = False
        else:
            self.log.event("region_check_failed", why=why, note="orders pulled; retrying every minute")
        return False

    # ----- account -----
    def cash(self) -> float:
        if self.client is None:
            return self.cfg.bankroll
        from py_clob_client_v2 import AssetType, BalanceAllowanceParams
        r = self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return float(r.get("balance", 0)) / 1e6

    def positions(self) -> dict[str, float]:
        """Shares held per token; also refreshes self.entry (average buy prices)."""
        if self.cfg.dry_run:
            return {}
        # One read of the wallet: the shares per token, their average price, and every row with
        # Polymarket's own price, so equity counts positions in markets the bot has not loaded.
        rows = pm.wallet_positions(self.cfg.funder)
        self.wallet_rows = rows
        pos: dict[str, float] = {}
        self.entry = {}
        for r in rows:
            pos[r["token_id"]] = pos.get(r["token_id"], 0.0) + r["size"]
            if r.get("avg", 0) > 0:
                self.entry[r["token_id"]] = r["avg"]
        return pos

    ORDERS_REST_S = 30.0      # v1.55: full REST read of a market's open orders at least this often

    def open_orders(self, condition_id: str) -> list[dict]:
        """Our open orders in a market. v1.55: from the user feed while it is up, the market was read
        over REST in the last 30 s and the bot has not posted or cancelled there since (so a
        feed message still on its way can't hide or duplicate an order); otherwise over REST, as
        before, and that answer re-seeds the feed."""
        if self.client is None:
            return []
        now = time.time()
        f = self.feed
        synced = self.orders_synced.get(condition_id, 0.0)
        # v1.56: and only for a read made after the user feed last (re)connected: events sent while
        # it was reconnecting are lost (it reconnects whenever the picked markets change).
        if f is not None and f.ok("user") and condition_id not in self.orders_dirty \
                and now - synced < self.ORDERS_REST_S and synced > f.connected_at.get("user", now):
            return f.open_orders(condition_id)
        from py_clob_client_v2 import OpenOrderParams
        rows = self.client.get_open_orders(OpenOrderParams(market=condition_id))
        if f is not None:
            f.seed_orders(condition_id, rows or [])
            self.orders_synced[condition_id] = now
            self.orders_dirty.discard(condition_id)
        return rows

    def cancel(self, ids: list[str]):
        resp = None
        if ids and self.client is not None:
            resp = self.client.cancel_orders(ids)
        # Orders Polymarket could not cancel (usually: already matched) stay tracked, so the next
        # cycle sees them gone and treats them as filled.
        gone = set(ids)
        if isinstance(resp, dict) and isinstance(resp.get("not_canceled"), dict):
            gone -= set(resp["not_canceled"])
        for oid in gone:
            self.my_orders.pop(oid, None)
        self.orders_touched(ids, gone)

    def orders_touched(self, ids, gone=()):
        """After a cancel: the markets involved are read over REST next time (v1.55), and the
        feed forgets the cancelled orders for good (a late PLACEMENT can't bring one back)."""
        f = self.feed
        if f is None or not ids:
            return
        for oid in ids:
            m = (f.orders.get(str(oid)) or {}).get("market")
            if m:
                self.orders_dirty.add(m)
            else:
                self.orders_dirty.update(self.infos)
        for oid in gone:
            f.drop_order(oid)

    def cancel_all(self):
        if self.client is not None:
            self.client.cancel_all()
        self.my_orders.clear()
        self.orders_dirty.update(self.infos)

    def check_buy_fills(self, cid: str, open_orders: list[dict], pos: dict[str, float],
                        info) -> bool:
        """True while this market must not get new buys: one of our buy orders was matched
        (it left the book before expiring without us cancelling it, or shows a matched size)
        and Polymarket's position feed, which lags by up to a minute or so, doesn't show the
        shares yet. Without this the bot sees "no shares, no order" and buys the same amount
        again (100 NO instead of 50 on Dec 3)."""
        now = time.time()
        tokens = (info.yes_token, info.no_token)
        snap = {t: pos.get(t, 0.0) for t in tokens}
        open_ids = {o.get("id") for o in open_orders}
        matched = [o for o in open_orders if str(o.get("side", "")).upper() == "BUY"
                   and float(o.get("size_matched") or 0) > 0]
        for oid, rec in list(self.my_orders.items()):
            if rec["cid"] != cid or oid in open_ids:
                continue
            self.my_orders.pop(oid)
            if rec["side"] == "BUY" and now < rec["until"] - 5:
                matched.append({"id": oid})
                if rec.get("token") and rec.get("price"):
                    self.fill_px[rec["token"]] = (now, "BUY", rec["price"])
                    p = self.pending_buys.get(rec["token"])
                    if rec.get("size") and (p is None or now - p["ts"] > 60):   # else: seen on the live feed
                        self.note_pending_buy(rec["token"], rec["size"], rec["price"], now, self.prev_pos)
        if matched and cid not in self.buy_hold:
            self.buy_hold[cid] = {"since": now, "pos": snap}
            self.log.event("buy_filled_wait", market=info.slug,
                           note="a buy was matched; no new buys here until the shares show up")
        hold = self.buy_hold.get(cid)
        if hold is None:
            return False
        if any(abs(snap[t] - hold["pos"].get(t, 0.0)) >= 0.01 for t in tokens) \
                or now - hold["since"] > 600:
            self.buy_hold.pop(cid, None)
            return bool(matched)
        return True

    def cancel_market(self, info: pm.MarketInfo, why: str, buys_only: bool = False, keep_manual: bool = False):
        """Cancel the market's orders; with buys_only, the resting exit sells of held shares stay;
        with keep_manual, orders placed by hand from the panel (v1.55) stay."""
        ids = [o["id"] for o in self.open_orders(info.condition_id)
               if (not buys_only or str(o.get("side", "")).upper() != "SELL")
               and not (keep_manual and str(o.get("id")) in self.manual_orders)]
        if ids:
            self.cancel(ids)
            self.log.event("pulled", market=info.slug, orders=len(ids), why=why,
                           **({"kept": "exit sells"} if buys_only else {}))

    def holds(self, info: pm.MarketInfo, pos: dict | None = None) -> bool:
        pos = self.last_pos if pos is None else pos
        return max(pos.get(info.yes_token, 0.0), pos.get(info.no_token, 0.0)) >= 0.01

    def post(self, info: pm.MarketInfo, q, ttl: float | None = None, post_only: bool = True) -> str | None:
        token_id = info.yes_token if q.token == "YES" else info.no_token
        ttl = self.cfg.order_ttl_s if ttl is None else ttl
        # Polymarket applies a 60 s security buffer to GTD expirations, so add it on top.
        expiration = int(time.time() + ttl + 60) if ttl > 0 else 0
        if self.client is None:
            return None
        from py_clob_client_v2 import OrderArgs, OrderType

        # Protocol V2 markets (CLOB "version": "v2") take the outcome's position id, which the
        # library signs for Exchange V3. Signing them with token_id gives a valid signature for
        # the wrong exchange, and Polymarket answers "signature does not match order hash".
        asset = {"position_id": token_id} if info.protocol == "v2" else {"token_id": token_id}

        def build():
            return self.client.create_order(OrderArgs(price=q.price, size=q.size, side=q.side,
                                                      expiration=expiration, **asset))
        order = build()
        if int(self.cfg.signature_type) == 3 and not self.sig_checked:
            if self.check_wallet_signature(order):
                order = build()
        self.orders_dirty.add(info.condition_id)     # v1.55: read this market over REST next time
        try:
            resp = self.client.post_order(order, OrderType.GTD if expiration else OrderType.GTC,
                                          post_only=post_only)
        except Exception as e:
            self.note_rejection(str(e))
            raise
        if not resp or not resp.get("success", True) or resp.get("errorMsg"):
            self.note_rejection(str((resp or {}).get("errorMsg", "")))
            self.log.event("post_failed", market=info.slug, quote=q.__dict__, resp=resp)
            return None
        self.sig_rejects = 0
        return resp.get("orderID") or resp.get("orderId")

    SIG_REJECT_LIMIT = 3

    def note_rejection(self, text: str):
        """Stop instead of retrying forever when Polymarket keeps rejecting our signatures."""
        if "signature" not in text.lower():
            return
        self.sig_rejects += 1
        if self.sig_rejects >= self.SIG_REJECT_LIMIT:
            try:
                self.client.cancel_all()
            except Exception:
                pass
            self.refuse(f"Polymarket rejected {self.sig_rejects} orders in a row because of their "
                        f"signature ({text[:160]}). Stopped; no orders are left open. Check "
                        "PRIVATE_KEY, FUNDER_ADDRESS and SIGNATURE_TYPE in .env (README, Live trading).")

    def check_wallet_signature(self, order) -> bool:
        """Before the first deposit-wallet order: ask the wallet on Polygon whether it accepts the
        signature. Returns True when the order must be signed again (switched to plain signing).
        Refuses to trade when the wallet accepts neither format."""
        from eth_account import Account

        from . import wallet
        self.sig_checked = True
        if wallet.last_typed is None:
            return False
        key_addr = Account.from_key(self.cfg.private_key).address
        # v1.59: the answer for this key and wallet is kept from the last start (it took ~4 s
        # before the first order); a new key or wallet is checked again, and signature rejections
        # still stop the bot (note_rejection)
        memo = self.cfg.state_dir.parent / "wallet_check.json"
        try:
            old = json.loads(memo.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        if old.get("key") == key_addr and str(old.get("wallet", "")).lower() == str(self.cfg.funder).lower() \
                and old.get("verdict") in ("ok", "plain"):
            if old["verdict"] == "plain":
                wallet.plain_signatures = True
                return True
            return False
        res = wallet.diagnose(self.cfg.funder, key_addr, wallet.last_typed, order.signature,
                              self.cfg.private_key)
        if res.get("verdict") in ("ok", "plain"):
            try:
                memo.write_text(json.dumps({"key": key_addr, "wallet": self.cfg.funder,
                                            "verdict": res["verdict"], "at": time.time()}), encoding="utf-8")
            except OSError:
                pass
        self.log.event("wallet_check", verdict=res["verdict"], why=res.get("why", ""),
                       key=wallet.short(key_addr), wallet=wallet.short(self.cfg.funder),
                       owner=wallet.short(res.get("owner") or ""))
        if res["verdict"] == "plain":
            wallet.plain_signatures = True
            self.log.event("signing_switched", note="the account wallet takes the owner's plain "
                                                    "signature; orders are signed that way now")
            return True
        if res["verdict"] == "bad":
            self.refuse(wallet.explain(res, self.cfg.funder, key_addr))
        return False

    # ----- main loop -----
    def scan_now(self) -> dict | None:
        """One scanner run (the markets quoted now are kept unless beaten by 25% or failing a filter)."""
        try:
            now = time.time()
            excluded = {c: t for c, t in dict(self.excluded).items() if t > now}
            hold_s = self.cfg.pick_hold_min * 60
            hold = {c for c in self.picks if now - self.picked_at.get(c, 0.0) < hold_s}
            own: dict[str, list] = {}
            for o in self.own_orders:
                own.setdefault(o.get("cid"), []).append(o)
            return scanner.scan(self.cfg, self.log, exclude=set(excluded), quoting=set(self.picks),
                                feed=self.feed, hold=hold, own=own)
        except Exception as e:
            self.log.event("scan_error", error=repr(e))
            return None

    def run_scan(self):
        """Pick the markets to quote (AUTO_MARKETS). Keeps the previous picks if the scan fails."""
        self.last_scan = time.time()
        self.excluded = {c: t for c, t in self.excluded.items() if t > self.last_scan}
        self.apply_scan(self.scan_now())

    def start_scan(self):
        """v1.52: rescan every minute in a background thread, so quoting, hedges and stops never wait
        on the ~5 s scan; refresh_infos applies the result on the main thread."""
        if self.scan_thread is not None and self.scan_thread.is_alive():
            return
        self.last_scan = time.time()
        self.excluded = {c: t for c, t in self.excluded.items() if t > self.last_scan}

        def job():
            self.scan_result = self.scan_now() or {}
        self.scan_thread = threading.Thread(target=job, name="scan", daemon=True)
        self.scan_thread.start()

    def apply_scan(self, result: dict | None):
        if not result:
            return
        result["next_scan"] = self.last_scan + self.cfg.scan_every_min * 60
        changed = set(result["picks"]) != set(self.picks)
        scanner.save(self.cfg.state_dir, result)
        now = time.time()
        for c in result["picks"]:
            if c not in self.picks:
                self.picked_at[c] = now           # v1.56: kept at least PICK_HOLD_MIN while it passes
        self.picked_at = {c: t for c, t in self.picked_at.items() if c in result["picks"]}
        self.picks = list(result["picks"])
        self.budgets = dict(result.get("budgets") or {})
        self.slot_fills = set(result.get("slot_fills") or [])
        self.watch_extra = list(result.get("watch") or [])
        rows = (result.get("candidates") or []) + (result.get("too_big") or [])
        self.scan_rows = {r["condition_id"]: r for r in rows if r.get("condition_id")}
        for r in rows:
            if r.get("condition_id") and r.get("slug"):
                self.slug_of[r["condition_id"]] = r["slug"]
        try:
            self.data.scan(result, now)
        except Exception as e:
            self.log.event("data_error", error=repr(e)[:200])
        if changed or not self.infos:
            self.last_info = 0.0                  # load the new picks' details now

    def market_cap(self, cid: str) -> float:
        """Most money one market's buy orders may use: its scanner budget with SIZE_BY_POOL, else
        MAX_MARKET_USD. v1.50: a market picked to fill an empty slot (minimum order over MAX_MARKET_USD)
        gets its budget, up to MAX_MARKET_SHARE of the bank, either way."""
        cap = self.budgets.get(cid) if self.cfg.size_by_pool and cid in self.budgets \
            else self.cfg.max_market_usd
        if cid in self.slot_fills and cid in self.budgets:
            cap = max(cap, min(self.budgets[cid], round(self.cfg.max_market_share * max(
                0.0, self.cfg.bankroll - self.cfg.reserve), 2)))
        return cap

    def active_ids(self) -> list[str]:
        if not self.cfg.auto_markets:
            return [m["condition_id"] for m in self.cfg.markets]
        return list(self.picks)

    def refresh_infos(self):
        if self.scan_result is not None:
            result, self.scan_result = self.scan_result, None
            self.apply_scan(result)
        if self.cfg.auto_markets and not self.state.stopped \
                and time.time() - self.last_scan >= self.cfg.scan_every_min * 60:
            if not self.picks:
                self.run_scan()                   # nothing to quote yet: wait for the first scan
            else:
                self.start_scan()
        if time.time() - self.last_info < INFO_EVERY_S and self.infos:
            return
        wanted = self.active_ids()
        infos: dict[str, pm.MarketInfo] = {}
        for cid in wanted:                        # in rank order: the best pick gets funded first
            try:
                infos[cid] = pm.market_info(cid)
            except Exception as e:  # keep the old info on a blip
                self.log.event("info_error", condition_id=cid, error=str(e))
                if cid in self.infos:
                    infos[cid] = self.infos[cid]
        # Markets that left the list: cancel their orders; keep the ones we still hold shares in
        # (quoted sell-only until the position is gone).
        pos = self.positions()
        # Also look at markets from before a restart (saved in state.json) so shares bought there
        # are still marked for the stop-loss and sold off.
        previous = dict(self.infos)
        held_cids = list(self.state.data.get("markets", []))
        if self.client is not None:
            # Live: every market the wallet holds shares in, also ones bought before a reset or
            # by hand, so they are marked in equity and get their exit sells.
            try:
                held_cids += [r["condition_id"] for r in pm.wallet_positions(self.cfg.funder)
                              if r["condition_id"] and not r["redeemable"] and r["size"] >= 0.01]
            except Exception as e:
                self.log.event("positions_error", error=str(e)[:160])
        for cid in dict.fromkeys(held_cids):
            if cid not in previous and cid not in infos:
                try:
                    previous[cid] = pm.market_info(cid)
                except Exception as e:
                    self.log.event("info_error", condition_id=cid, error=str(e))
        for cid, info in previous.items():
            if cid in infos:
                continue
            # v1.56: shares held here: keep the exit sell (it was cancelled and re-posted at every
            # change of the picks, Dec 9 RSA every 30-60 s); only the buys go.
            held_here = pos.get(info.yes_token, 0) > 0.01 or pos.get(info.no_token, 0) > 0.01
            self.cancel_market(info, "no longer picked", buys_only=held_here, keep_manual=True)
            if pos.get(info.yes_token, 0) > 0.01 or pos.get(info.no_token, 0) > 0.01:
                infos[cid] = info
                if cid not in self.exiting:
                    self.exiting.add(cid)
                    self.log.event("exit_only", market=info.slug,
                                   note="dropped by the scanner; only selling the shares we hold")
            else:
                self.exiting.discard(cid)
                self.log.event("dropped", market=info.slug, note="no longer picked by the scanner")
        for cid in wanted:
            self.exiting.discard(cid)
        self.infos = infos
        self.last_info = time.time()
        if self.state.data.get("markets") != list(infos):
            self.state.data["markets"] = list(infos)
            self.state.save()

    def tradable(self, info: pm.MarketInfo) -> str | None:
        if not info.accepting_orders:
            return "not accepting orders"
        if info.daily_rate < self.cfg.min_daily_rate:
            return f"reward pool ${info.daily_rate:.0f}/day below MIN_DAILY_RATE"
        if info.end_date_iso:
            end = dt.datetime.fromisoformat(info.end_date_iso.replace("Z", "+00:00"))
            hours = (end - dt.datetime.now(dt.timezone.utc)).total_seconds() / 3600
            if hours < self.cfg.min_hours_to_end:
                return f"ends in {hours:.0f}h"
        return None

    def equity(self, cash: float, pos: dict[str, float], mids: dict[str, float]) -> float:
        """Cash plus every position: at our book mid where we have one, otherwise (live) at
        Polymarket's own price for it, so shares in a market not loaded yet still count."""
        val = cash
        counted = set()
        for info in self.infos.values():
            mid = mids.get(info.condition_id)
            if mid is None:
                continue
            val += pos.get(info.yes_token, 0) * mid + pos.get(info.no_token, 0) * (1 - mid)
            counted.update((info.yes_token, info.no_token))
        for r in self.wallet_rows:
            if r["token_id"] not in counted:
                val += r["value"] if r["value"] > 0 else r["size"] * r["price"]
        return val

    PENDING_BUY_S = 180.0      # a filled buy the positions feed still doesn't show counts this long
    STOP_CONFIRM_S = 15.0      # the P&L must stay past the stop-loss limit this long

    def note_pending_buy(self, token: str, size: float, price: float, now: float, base: dict[str, float]):
        """v1.65: a buy of ours filled. The cash is gone at once, the shares show up in the positions
        feed seconds later; until then they count at what they cost (see pending_value)."""
        p = self.pending_buys.setdefault(token, {"base": base.get(token, 0.0), "size": 0.0, "usd": 0.0, "ts": now})
        p["size"] += float(size)
        p["usd"] += float(size) * float(price)
        p["ts"] = now

    def pending_value(self, pos: dict[str, float], now: float | None = None) -> float:
        """Cost of the bought shares the positions feed doesn't show yet."""
        now = now or time.time()
        val = 0.0
        for token, p in list(self.pending_buys.items()):
            shown = max(0.0, pos.get(token, 0.0) - p["base"])
            missing = p["size"] - shown
            if missing < 0.01 or now - p["ts"] > self.PENDING_BUY_S:
                self.pending_buys.pop(token)
                continue
            val += missing * p["usd"] / p["size"]
        return val

    def stop_loss_waits(self, drawdown: float, eq: float, now: float | None = None) -> bool:
        """v1.65: True while a P&L past the stop-loss limit is not confirmed yet. All 5 stops from Dec 3
        to Dec 18 fired seconds after a buy, on one reading with the cash gone and the shares not
        there yet. No new buys while waiting."""
        now = now or time.time()
        d = self.state.data
        past = drawdown - float(d.get("stop_floor") or 0.0) <= -self.cfg.max_loss
        if not past or self.state.stopped or d.get("stop_restart"):
            self.stop_since = None
            return False
        if self.stop_since is None:
            self.stop_since = now
            self.log.event("stop_loss_confirming", equity=round(eq, 4), pnl=round(drawdown, 4),
                           note=f"past the limit: no new buys, stopping if it still is in {self.STOP_CONFIRM_S:g} s")
        return now - self.stop_since < self.STOP_CONFIRM_S

    def note_live_fills(self, pos: dict[str, float], mids: dict[str, float]):
        """Live: log a "fill" whenever the shares held in one of our markets change, so the panel's
        Fills tab and the event log show real fills. Buys are priced from the change in
        Polymarket's average price (else our order's price); sells at what they really got: a
        market sell's average price or the live feed's price, and only failing that the mid."""
        tokens = {}
        for cid, info in self.infos.items():
            tokens[info.yes_token] = (info, "YES", cid)
            tokens[info.no_token] = (info, "NO", cid)
        prev, prev_entry = self.held, self.held_entry
        self.held = {t: pos.get(t, 0.0) for t in tokens}
        self.held_entry = {t: self.entry.get(t) for t in tokens}
        if prev is None:                       # first look: what we hold now is the starting point
            return
        for t, (info, outcome, cid) in tokens.items():
            if t not in prev:                  # a market that just joined: nothing to compare yet
                continue
            new, old = self.held[t], prev[t]
            delta = new - old
            if abs(delta) < 0.01:
                continue
            price = None
            side = "BUY" if delta > 0 else "SELL"
            # What we know of the fill itself: a market sell's average price (hedge, kill switch,
            # position stop), or the price the live feed / our order showed, from the last 3 min.
            known = self.fill_px.get(t)
            known = known[2] if known and known[1] == side and time.time() - known[0] < 180 else None
            if delta > 0:
                a_new, a_old = self.held_entry.get(t), prev_entry.get(t) or 0.0
                if a_new:
                    price = (a_new * new - a_old * old) / delta
                if price is None or not 0 < price < 1:
                    price = known
            elif known:
                price = known
            elif cid in mids:                  # sold with no price known: the mid, as a guess
                mid = mids[cid]
                price = mid if outcome == "YES" else 1 - mid
            self.log.event("fill", market=info.slug, token=outcome, side=side,
                           size=round(abs(delta), 4),
                           price=round(price, 4) if price is not None and 0 < price < 1 else None,
                           held=round(new, 4))
            try:
                tk = self.last_taker.get(t)
                self.data.fill(info, outcome, side, round(abs(delta), 4),
                               round(price, 4) if price is not None and 0 < price < 1 else None,
                               round(new, 4), book=self.last_books.get(cid),
                               taker=tk if tk and time.time() - tk["ts"] < 180 else None,
                               pause=self.skip_reason.get(cid), scan=self.scan_rows.get(cid),
                               picked_at=self.picked_at.get(cid), how=self.sale_kind(t, side))
            except Exception as e:
                self.log.event("data_error", error=repr(e)[:200])

    def kill_switch(self) -> dict:
        """Cancel every open order, then sell every share the wallet holds at the market (FAK:
        whatever the book takes now, at any price). All sells go out at the same time. Used by
        the panel's Kill switch, inside the running bot when there is one."""
        from concurrent.futures import ThreadPoolExecutor
        t0 = time.time()
        self.cancel_all()
        rows = [r for r in pm.wallet_positions(self.cfg.funder)
                if not r["redeemable"] and r["size"] >= 0.01]
        self.log.event("kill_switch", positions=len(rows),
                       note="cancelled all orders; selling every position at market")
        protocols = {cid: i.protocol for cid, i in self.infos.items()}
        with ThreadPoolExecutor(max_workers=max(1, min(8, len(rows)))) as ex:
            results = list(ex.map(lambda r: self.kill_sell(r, protocols), rows))
        sold, failed = sum(results), len(results) - sum(results)
        self.log.event("kill_done", sold=sold, failed=failed, seconds=round(time.time() - t0, 2))
        self.write_status("stopped", note=f"kill switch: {sold} sold, {failed} failed")
        return {"sold": sold, "failed": failed}

    def kill_sell(self, r: dict, protocols: dict, event: str = "kill_sell", floor: float | None = None) -> bool:
        """One market sell of a whole position; logs what the book paid against its price before.
        With `floor` (hedges) it is a FAK limit: nothing sells under that price, the rest stays held."""
        from py_clob_client_v2 import MarketOrderArgs, OrderType
        t0 = time.time()
        size = math.floor(r["size"] * 100) / 100
        try:
            proto = protocols.get(r["condition_id"]) or pm.market_info(r["condition_id"]).protocol
            asset = {"position_id": r["token_id"]} if proto == "v2" else {"token_id": r["token_id"]}
            limit = {"price": floor} if floor else {}
            order = self.client.create_market_order(MarketOrderArgs(
                amount=size, side="SELL", order_type=OrderType.FAK, **limit, **asset))
            resp = self.client.post_order(order, OrderType.FAK)
            ok = bool(resp) and resp.get("success", True) and not resp.get("errorMsg")
            got = None
            if isinstance(resp, dict):
                try:      # USDC received / shares sold = the average price paid
                    got = float(resp.get("takingAmount") or 0) / float(resp.get("makingAmount") or 0)
                except (TypeError, ValueError, ZeroDivisionError):
                    got = None
            if ok:
                self.sell_kind[r["token_id"]] = (time.time(), event)
            if ok and got:
                self.fill_px[r["token_id"]] = (time.time(), "SELL", got)
            self.log.event(event, market=r["slug"], outcome=r["outcome"], size=size,
                           price_before=r["price"], avg_price=round(got, 4) if got else None,
                           floor=floor, ok=ok, seconds=round(time.time() - t0, 2),
                           resp={k: resp.get(k) for k in ("status", "errorMsg", "orderID",
                                                          "makingAmount", "takingAmount")}
                           if isinstance(resp, dict) else str(resp)[:160])
            return bool(ok)
        except Exception as e:
            self.log.event(event, market=r["slug"], outcome=r["outcome"], size=size,
                           ok=False, error=str(e)[:200], seconds=round(time.time() - t0, 2))
            return False

    POS_STOP_PAUSE_S = 1800        # after a position stop, no new buys in that market for 30 min
    POS_STOP_REFIRE_S = 120        # the positions feed can lag a sale: don't sell the same shares twice

    def check_position_stops(self, pos: dict[str, float], books: dict):
        """Per-position stop-loss (POSITION_STOP): when what the book pays now for shares we hold
        (the best bid of that token) is at or under the stop price worked out from their average
        buy price, cancel that market's orders and sell the whole position at market."""
        now = time.time()
        for cid, info in list(self.infos.items()):
            book = books.get(cid)
            if book is None:
                continue
            for token, name, bid in ((info.yes_token, "YES", book.best_bid),
                                     (info.no_token, "NO",
                                      None if book.best_ask is None else 1 - book.best_ask)):
                size = pos.get(token, 0.0)
                entry = self.entry.get(token)
                if size < 0.01 or not entry or bid is None or f"{info.slug}|{name}" in self.no_hedge:
                    continue
                if now - self.pos_stop_fired.get(token, 0) < self.POS_STOP_REFIRE_S:
                    continue
                stop = config_mod.position_stop_price(self.cfg.position_stop, entry)
                if stop is None or bid > stop + 1e-9:
                    continue
                self.pos_stop_fired[token] = now
                self.pos_stop_until[cid] = now + self.cfg.pos_stop_pause_s
                self.save_cooldowns()
                self.cancel_market(info, "position stop-loss")
                self.quoting.discard(cid)
                self.log.event("position_stop", market=info.slug, token=name, size=round(size, 4),
                               entry=round(entry, 4), bid=round(bid, 4), stop=round(stop, 4),
                               loss=round((bid - entry) * size, 2), rule=self.cfg.position_stop)
                if self.can_sell():
                    row = {"token_id": token, "condition_id": cid, "slug": info.slug, "outcome": name,
                           "size": size, "price": bid}
                    self.kill_sell(row, {cid: info.protocol}, event="position_stop_sell")
                pos[token] = 0.0                     # sold: no exit sell for these shares this cycle

    def position_actions(self, pos: dict[str, float], books: dict):
        """The panel's Fills tab actions:
        - no_hedge.json: positions to keep holding ("slug|YES" keys): no hedge, position stop or
          resting exit sell for them; the kill switch and the stop-loss still apply.
        - close-*.req files: "Close position": sell those shares at market now, then no new buys
          in that market for HEDGE_COOLDOWN_MIN, as after a hedge."""
        data = {}
        try:
            data = json.loads((self.cfg.state_dir / "no_hedge.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        keep = set(data) if isinstance(data, dict) else set()
        if keep != self.no_hedge:
            self.log.event("no_hedge", positions=sorted(keep),
                           note="held by hand from the panel: no automatic sells for these")
        self.no_hedge = keep
        for req in sorted(self.cfg.state_dir.glob("close-*.req")):
            try:
                key = req.read_text(encoding="utf-8").strip()
                req.unlink()
            except OSError:
                continue
            slug, _, name = key.rpartition("|")
            hit = [(cid, i) for cid, i in self.infos.items() if i.slug == slug]
            if not hit or name not in ("YES", "NO"):
                self.log.event("manual_close", market=slug, outcome=name, ok=False,
                               error="market not found among the bot's markets")
                continue
            cid, info = hit[0]
            token = info.yes_token if name == "YES" else info.no_token
            size = pos.get(token, 0.0)
            if size < 0.01:
                self.log.event("manual_close", market=slug, outcome=name, ok=False,
                               error="no shares held")
                continue
            book = books.get(cid)
            bid = None
            if book is not None:
                bid = book.best_bid if name == "YES" else (
                    None if book.best_ask is None else round(1 - book.best_ask, 6))
            now = time.time()
            self.cancel_market(info, "close position (panel)")     # frees shares held by our sells
            self.quoting.discard(cid)
            self.pos_stop_fired[token] = now
            self.pos_stop_until[cid] = now + self.cfg.hedge_cooldown_s
            self.save_cooldowns()
            self.no_hedge.discard(key)
            if self.client is None:
                self.log.event("manual_close", market=slug, outcome=name, size=round(size, 4), ok=False,
                               note="not live: nothing to sell")
                continue
            row = {"token_id": token, "condition_id": cid, "slug": slug, "outcome": name,
                   "size": size, "price": bid}
            self.kill_sell(row, {cid: info.protocol}, event="manual_close")
            pos[token] = 0.0

    def manual_path(self):
        return self.cfg.state_dir / "manual_orders.json"

    def load_manual(self) -> dict:
        try:
            d = json.loads(self.manual_path().read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def recent_sells(self, cid: str, info) -> dict:
        """v1.61: sizes of the sells that hit each token's bid over the fill-risk window, from the
        scanner's trade cache (read incrementally; nothing is read while the feed saw no trade)."""
        now = time.time()
        try:
            rows, _start = scanner.market_trades(cid, now, tokens=[info.yes_token, info.no_token])
        except Exception as e:
            self.log.event("fill_risk_error", market=info.slug, error=str(e)[:160])
            return {"YES": [], "NO": []}
        return scanner.taker_sell_sizes(rows, info.yes_token, now - self.cfg.fill_risk_window_s)

    def apply_fill_risk(self, cid: str, info, book, params, wanted: list) -> list:
        """v1.61 fill-risk rule: each buy goes where expected reward minus expected fill loss is best,
        its current price (Back off already applied) or 1 tick further back, or is dropped when both
        lose. The loss counts the last hour's sells that would get past the shares in front of us
        (replay Dec 3-10: after such a sell, sells reached a bid 1 tick back 7x faster)."""
        sells = self.recent_sells(cid, info)
        tokens = {"YES": info.yes_token, "NO": info.no_token}
        own = {}
        for o in self.open_orders(cid):
            if str(o.get("side", "")).upper() == "BUY":
                try:
                    left = float(o.get("original_size") or 0) - float(o.get("size_matched") or 0)
                    own[(str(o.get("asset_id")), round(float(o.get("price")), 4))] = left
                except (TypeError, ValueError):
                    pass
        out, notes = [], {}
        for q in wanted:
            if q.side != "BUY":
                out.append(q)
                continue
            mine = own.get((tokens[q.token], round(q.price, 4)), 0.0)
            new, why = fill_risk_pick(book, params, info.tick or 0.01, q, sells.get(q.token, []),
                                      self.cfg.fill_risk_window_s, self.cfg.loss_per_share, own=mine)
            biggest = why.get("biggest_sell", 0.0)
            self.fill_danger[(cid, q.token)] = biggest
            self.fill_ahead[(cid, q.token)] = why.get("q_ahead")
            state = "skip" if new is None else f"{why.get('ticks_back', 0)} back"
            notes[q.token] = state
            key = (cid, q.token)
            if self.fill_risk_state.get(key) != state:
                self.fill_risk_state[key] = state
                self.log.event("fill_risk", market=info.slug, token=q.token, choice=state,
                               price=new.price if new is not None else q.price, **why)
            if new is not None:
                out.append(new)
                self.fill_pred[cid] += why.get("loss_day", 0.0)
            else:
                self.fill_skipped[cid] = True
        return out

    def queue_thinned(self, cid: str, info) -> bool:
        """v1.61: True when, on the live book, the shares in front of one of our resting bids are now
        fewer than the biggest sell of the last hour: that sell would reach us, so re-decide."""
        b = self.feed.books.get(info.yes_token) if self.feed is not None else None
        if b is None:
            return False
        tick = info.tick or 0.01
        for oid, rec in self.my_orders.items():
            if rec.get("cid") != cid or rec.get("side") != "BUY":
                continue
            name = "YES" if rec.get("token") == info.yes_token else "NO"
            danger = self.fill_danger.get((cid, name), 0.0)
            decided = self.fill_ahead.get((cid, name))
            if danger <= 0 or (decided is not None and decided < danger):
                continue                       # nothing big lately, or already decided knowing it
            px = float(rec.get("price") or 0)
            if name == "YES":
                ahead = sum(sz for p, sz in b.bids.items() if p >= px - tick / 2)
            else:
                ahead = sum(sz for p, sz in b.asks.items() if p <= 1 - px + tick / 2)
            if ahead - float(rec.get("size") or 0) < danger:
                return True
        return False

    def mark_manual_for_repost(self):
        """v1.61: Stop cancels every order, the ones placed by hand from the panel too. Keep them in
        manual_orders.json marked "repost" so the next Start places them again (same price and size)."""
        if not self.manual_orders:
            return
        for v in self.manual_orders.values():
            v["repost"] = True
        self.save_manual()
        self.log.event("manual_saved", orders=len(self.manual_orders),
                       note="hand-placed orders cancelled by Stop: placed again on the next Start")

    def repost_manual(self, pos: dict[str, float]):
        """v1.61: place again the hand-placed orders that Stop cancelled. A sell only for the shares
        still held (all of them if fewer than ordered); dropped when the market is gone or nothing is held."""
        todo = [(k, v) for k, v in self.manual_orders.items() if v.get("repost")]
        if not todo:
            return
        for k, v in todo:
            self.manual_orders.pop(k, None)
            hit = [i for i in self.infos.values() if i.slug == v.get("market")]
            name, side = v.get("token"), v.get("side")
            price, size = float(v.get("price") or 0), float(v.get("size") or 0)
            why = None
            if not hit:
                why = "market not among the bot's markets"
            elif self.client is None:
                why = "not live"
            info = hit[0] if hit else None
            if info is not None and side == "SELL" and why is None:
                held = pos.get(info.yes_token if name == "YES" else info.no_token, 0.0)
                if held < 0.01:
                    why = "no shares held any more"
                size = min(size, math.floor(held * 100) / 100)
            if why is None and size < (info.min_order or 5):
                why = "under the 5-share order minimum"
            oid = None
            if why is None:
                try:
                    oid = self.post(info, Quote(name, side, round(price, 4), round(size, 2)), ttl=0)
                except Exception as e:
                    why = str(e)[:200]
            if oid:
                self.manual_orders[str(oid)] = {"market": v.get("market"), "token": name, "side": side,
                                                "price": price, "size": size, "at": time.time()}
            self.log.event("manual_reposted", market=v.get("market"), token=name, side=side, price=price,
                           size=size, ok=bool(oid), **({"order_id": oid} if oid else {"why": why}))
        self.save_manual()

    def save_manual(self):
        try:
            tmp = self.manual_path().with_suffix(".tmp")
            tmp.write_text(json.dumps(self.manual_orders), encoding="utf-8")
            os.replace(tmp, self.manual_path())
        except OSError:
            pass

    def save_cooldowns(self):
        """v1.60: the no-buy cooldowns go to state.json (expired ones dropped)."""
        now = time.time()
        self.pos_stop_until = {k: v for k, v in self.pos_stop_until.items() if v > now}
        self.no_buy_until = {k: v for k, v in self.no_buy_until.items() if v > now}
        new = ({k: round(v, 1) for k, v in self.pos_stop_until.items()},
               {k: round(v, 1) for k, v in self.no_buy_until.items()})
        if new == (self.state.data.get("pos_stop_until"), self.state.data.get("no_buy_until")):
            return
        self.state.data["pos_stop_until"], self.state.data["no_buy_until"] = new
        self.state.save()

    def order_requests(self):
        """v1.55, the panel's Orders tab:
        - cancel-*.req: cancel that order id (one of the bot's quotes comes back next cycle unless
          the market is paused or avoided);
        - order-*.req: place an order by hand ({"market": slug, "token": "YES"/"NO", "side",
          "price", "size", "post_only"}), good till cancelled. The bot leaves it alone (no
          re-pricing or cancelling) until it fills or is cancelled from the panel."""
        for req in sorted(self.cfg.state_dir.glob("cancel-*.req")):
            try:
                oid = req.read_text(encoding="utf-8").strip()
                req.unlink()
            except OSError:
                continue
            if not oid:
                continue
            ok, err = True, None
            # v1.60: one of the bot's own buys cancelled by hand stays off: no buys on that token in
            # that market for MANUAL_CANCEL_MIN (it used to come back on the next cycle, 5 s later)
            mine = None if oid in self.manual_orders else next(
                (o for o in self.own_orders if str(o.get("id")) == oid), None)
            try:
                self.cancel([oid])
            except Exception as e:
                ok, err = False, str(e)[:160]
            self.manual_orders.pop(oid, None)
            self.save_manual()
            extra = {}
            if ok and mine is not None and str(mine.get("side", "")).upper() == "BUY":
                info = self.infos.get(mine.get("cid"))
                if info is not None:
                    tid = info.yes_token if mine.get("token") == "YES" else info.no_token
                    until = time.time() + MANUAL_CANCEL_MIN * 60
                    self.no_buy_until[f"{info.condition_id}|{tid}"] = until
                    self.save_cooldowns()
                    extra = {"market": info.slug, "token": mine.get("token"),
                             "note": f"no buys of {mine.get('token')} here for {MANUAL_CANCEL_MIN:g} min"}
            self.log.event("manual_cancel", order_id=oid, ok=ok, **extra, **({"error": err} if err else {}))
        for req in sorted(self.cfg.state_dir.glob("order-*.req")):
            try:
                d = json.loads(req.read_text(encoding="utf-8"))
                req.unlink()
            except (OSError, ValueError):
                try:
                    req.unlink()
                except OSError:
                    pass
                continue
            self.manual_order(d if isinstance(d, dict) else {})

    def manual_order(self, d: dict):
        slug, name = str(d.get("market", "")), str(d.get("token", "")).upper()
        side = str(d.get("side", "")).upper()
        try:
            price, size = float(d.get("price")), float(d.get("size"))
        except (TypeError, ValueError):
            price = size = 0.0
        hit = [i for i in self.infos.values() if i.slug == slug]
        err = None
        if not hit:
            err = "market not found among the bot's markets"
        elif name not in ("YES", "NO") or side not in ("BUY", "SELL"):
            err = "token must be YES or NO and side BUY or SELL"
        elif not 0 < price < 1 or size <= 0:
            err = "price must be between 0 and 1 and shares above 0"
        elif self.client is None:
            err = "not live: nothing placed"
        if err:
            self.log.event("manual_order", market=slug, token=name, side=side, price=price, size=size,
                           ok=False, error=err)
            return
        info = hit[0]
        q = Quote(name, side, round(price, 4), round(size, 2))
        try:
            oid = self.post(info, q, ttl=0, post_only=bool(d.get("post_only", True)))
        except Exception as e:
            self.log.event("manual_order", market=slug, token=name, side=side, price=price, size=size,
                           ok=False, error=str(e)[:200])
            return
        if oid:
            self.manual_orders[str(oid)] = {"market": slug, "token": name, "side": side, "price": price,
                                            "size": size, "at": time.time()}
            self.save_manual()
        self.log.event("manual_order", market=slug, token=name, side=side, price=price, size=size,
                       ok=bool(oid), **({"order_id": oid} if oid else {}))

    def whole_balance(self) -> float:
        """Cash plus what the shares held are worth now (live), as at the start with BANKROLL=all."""
        cash = self.cash()
        try:
            held = sum(r["value"] for r in pm.wallet_positions(self.cfg.funder) if not r["redeemable"])
        except Exception as e:
            held = 0.0
            self.log.event("positions_error", error=str(e)[:160])
        return cash + held

    def seed_balance(self, cash: float, now: float):
        """At the first cycle of a session that goes on from before (a restart): the first deposit
        check covers everything since the last one, so money added while the bot was stopped, or
        before v1.42 (which didn't look), moves the baseline too. From the last checked point in
        state.json, else the session's first equity.csv row."""
        self.balance_seeded = True
        if "start_equity" not in self.state.data:
            return                                   # a new session: its baseline is the cash now
        since = self.state.data.get("deposits_checked")
        if not (isinstance(since, list) and len(since) == 2):
            since = None
            try:
                with open(self.cfg.state_dir / "equity.csv", encoding="utf-8") as f:
                    for row in csv.DictReader(f):
                        since = [dt.datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp(),
                                 float(row["cash"])]
                        break
            except (OSError, ValueError, KeyError, TypeError):
                since = None
        if since:
            self.cash_snaps = [(float(since[0]), float(since[1])), (now, cash)]
            # v1.53: check the time the bot was stopped right away (a restart every few minutes
            # never got to it, and a reset right after a deposit lost it)
            try:
                act = history.fetch_activity(self.cfg.funder, pages=20, since=float(since[0]))
                self.transfer_check(float(since[0]), float(since[1]), now, cash, act, note=" (while stopped)")
                self.cash_snaps = [(now, cash)]
            except Exception as e:
                self.log.event("activity_error", error=str(e)[:160])
                self.last_balance = now - self.cfg.balance_every_s + 60

    def transfer_check(self, t0: float, c0: float, t1: float, c1: float, act: list[dict], note: str = ""):
        """Cash change over (t0, t1] minus what the wallet's own activity moved = a deposit or a
        withdrawal: it moves the P&L baseline, so it never counts as profit or loss. Over $1 only."""
        extra = round((c1 - c0) - history.cash_flows(act, t0, t1), 2)
        self.state.data["deposits_checked"] = [t1, c1]
        if abs(extra) >= 1.0 and "start_equity" in self.state.data:
            d = self.state.data
            d["start_equity"] = d["start_equity"] + extra
            d["deposits"] = round(d.get("deposits", 0.0) + extra, 2)
            self.state.save()
            iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.log.event("deposit" if extra > 0 else "withdrawal", usdc=extra, since=iso(t0), until=iso(t1),
                           total=d["deposits"],
                           note="money added to / taken from the wallet: moved the P&L "
                                "baseline, not counted as profit or loss" + note)
            self.record_transfer(t0, t1, extra, d["deposits"], c0, c1)
        self.state.save()
        return extra

    def final_transfer_check(self):
        """v1.53: at shutdown, check right away (no one-window lag) for money added since the last
        check. Dec 9: a $17.75 deposit landed at 05:10Z, the bot stopped at 05:14 and the session
        was reset at 05:16, before the delayed check ran; it closed at +$15.52 instead of -$2.23."""
        if self.client is None or not self.cfg.funder or "start_equity" not in self.state.data:
            return
        last = self.state.data.get("deposits_checked")
        if self.cash_snaps:
            last = list(self.cash_snaps[-1]) if not last or self.cash_snaps[-1][0] < last[0] else last
        if not (isinstance(last, list) and len(last) == 2):
            return
        try:
            now, cash = time.time(), self.cash()
            act = history.fetch_activity(self.cfg.funder, pages=20, since=float(last[0]))
            self.transfer_check(float(last[0]), float(last[1]), now, cash, act, note=" (checked at stop)")
        except Exception as e:
            self.log.event("activity_error", error=str(e)[:160], note="deposit check at stop")

    def record_transfer(self, t0, t1, usdc, total, c0, c1):
        """One row per deposit or withdrawal in transfers.csv (next to state/, so it outlives Reset
        session): when, how much, the running total, and the P&L baseline after it."""
        path = self.cfg.state_dir.parent / "transfers.csv"
        iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            new = not path.exists()
            with open(path, "a", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["ts", "type", "usdc", "session_total", "between", "cash_before", "cash_after",
                                "start_equity"])
                w.writerow([iso(t1), "deposit" if usdc > 0 else "withdrawal", f"{usdc:.2f}", f"{total:.2f}",
                            iso(t0), f"{c0:.4f}", f"{c1:.4f}", f"{self.state.data.get('start_equity', 0):.4f}"])
        except OSError as e:
            self.log.event("transfers_error", error=str(e)[:160])

    def stop_loss_check(self, drawdown: float, eq: float, pos: dict) -> bool:
        """The account stop-loss (MAX_LOSS / STOP_LOSS). After it fires the bot keeps running with no
        buys, selling the shares it holds, and stops once none are left (returns True then)."""
        d = self.state.data
        if d.pop("stop_restart", False):
            # Started again after a stop-loss (panel's Start): the limit counts from here, so it
            # can stop the bot again after a new loss of MAX_LOSS, not straight away.
            d["stop_floor"] = round(min(drawdown, 0.0), 4)
            self.state.save()
            self.log.event("stop_loss_cleared", pnl=round(drawdown, 4), max_loss=self.cfg.max_loss,
                           note="started again after the stop-loss: the limit counts from here")
        floor = float(d.get("stop_floor") or 0.0)
        if not self.state.stopped and drawdown - floor <= -self.cfg.max_loss:
            self.cancel_all()
            d.update(stopped=True, stopped_at=now_iso(), stop_equity=eq)
            self.state.save()
            self.log.event("STOP_LOSS", equity=round(eq, 4), pnl=round(drawdown, 4),
                           note="all orders cancelled, no new buys; shares held are still sold "
                                "(resting exit sell, hedge, big-drop hold) and the bot stops once "
                                "none are left")
        if self.state.stopped and not any(v >= 0.01 for v in pos.values()):
            self.log.event("stop_loss_done", note="nothing held: the bot stops")
            self.running = False
            return True
        return False

    def load_blocked(self):
        """blocked_markets.json next to state/ (the panel's "Avoid this market"): slug -> details."""
        path = self.cfg.state_dir.parent / "blocked_markets.json"
        try:
            m = path.stat().st_mtime
        except OSError:
            self.blocked, self.blocked_mtime = {}, None
            self.cfg.blocked = frozenset()
            return
        if m == self.blocked_mtime:
            return
        self.blocked_mtime = m
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self.blocked = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.blocked = {}
        self.cfg.blocked = frozenset(set(self.blocked) | {str(v.get("condition_id")) for v in self.blocked.values()
                                                           if isinstance(v, dict) and v.get("condition_id")})
        self.blocked_logged = {c for c in self.blocked_logged if c in self.cfg.blocked}

    def is_blocked(self, info) -> bool:
        b = getattr(self.cfg, "blocked", frozenset())
        return bool(b) and (info.slug in b or info.condition_id in b)

    def check_resume(self):
        """The panel's Start after a stop-loss (bot.resume): clear the stop and quote again; the
        stop-loss then counts from the P&L at this moment (see step)."""
        if not self.resume_file.exists():
            return
        try:
            self.resume_file.unlink()
        except OSError:
            pass
        if not self.state.stopped:
            return
        d = self.state.data
        for k in ("stopped", "stopped_at", "stop_equity"):
            d.pop(k, None)
        d["stop_restart"] = True
        self.state.save()
        self.last_scan = 0.0

    def run_state(self) -> str:
        if self.state.stopped:
            return "stop_exit"
        return "paused" if self.paused else "running"

    def check_balance(self, cash: float, now: float):
        """Live, every BALANCE_EVERY_MIN (5) minutes:
        - deposits and withdrawals: the cash change over the window before last, minus what the
          wallet's own activity moved (trades, rewards, redemptions), is money added or taken out.
          It moves the P&L baseline, so it never counts as profit or loss (one window late, so
          Polymarket's record has every trade of it). Over $1 only.
        - BANKROLL=all ("Whole balance"): size the money again from cash + positions now, so a
          deposit is used without a restart."""
        self.last_balance = now
        self.cash_snaps.append((now, cash))
        if len(self.cash_snaps) >= 3 and self.cfg.funder:
            (t0, c0), (t1, c1) = self.cash_snaps[-3], self.cash_snaps[-2]
            try:
                act = history.fetch_activity(self.cfg.funder, pages=20, since=t0)
            except Exception as e:
                act = None
                self.log.event("activity_error", error=str(e)[:160])
            if act is not None:
                self.transfer_check(t0, c0, t1, c1, act)
                self.cash_snaps = self.cash_snaps[-2:]
            else:                                # no record now: check the longer window next time
                self.cash_snaps = [self.cash_snaps[-3], self.cash_snaps[-1]]
        if not self.cfg.bankroll_all:
            return
        base = self.whole_balance()
        stop = self.cfg.stop_loss or "10%"
        if abs(base - self.cfg.bankroll) >= max(1.0, 0.05 * self.cfg.bankroll):   # else trading drift
            before = self.cfg.bankroll
            for k, v in config_mod.live_sizing(base, self.cfg.max_markets, stop).items():
                setattr(self.cfg, k, v)
        else:
            before = None
        if "start_equity" in self.state.data:      # the stop-loss stays a share of what was put in
            # (start + deposits), so it doesn't shrink as the balance falls from trading
            self.cfg.max_loss = config_mod.stop_loss_usd(stop, self.state.data["start_equity"])
        if before is None:
            return
        self.settings.max_market_usd = self.cfg.max_market_usd
        self.log.event("bankroll_set", bankroll=self.cfg.bankroll, before=round(before, 2), cash=round(cash, 2),
                       reserve=self.cfg.reserve, max_market_usd=self.cfg.max_market_usd,
                       max_loss=self.cfg.max_loss, note="whole balance, read again while running")
        if self.cfg.auto_markets:
            self.last_scan = 0.0               # pick and split the money again

    def settings_pending(self) -> bool:
        for f, seen in ((self.settings_file, self.settings_mtime), (self.rules_file, self.rules_mtime)):
            try:
                if f.stat().st_mtime != seen:
                    return True
            except FileNotFoundError:
                pass
        return False

    # Rules that decide which markets are picked: a change rescans right away.
    PICK_FIELDS = frozenset({"block_events", "event_terms", "block_avoid", "avoid_terms", "min_day_roi",
                             "max_volume_24h", "min_age_h", "score_by_loss", "fill_ratio", "loss_per_share",
                             "min_volume_24h", "min_book_depth", "min_daily_rate", "scan_max_spread",
                             "scan_min_days_to_end", "scan_max_day_move", "max_market_share",
                             "max_buy_price", "min_buy_price", "exit_depth_mult", "min_hours_to_end"})

    def check_live_rules(self):
        """v1.62: the Rules window saved while running (state/live_rules.json, {"env": {...}}): the
        new rules apply from this cycle, without Stop / Start."""
        try:
            mt = self.rules_file.stat().st_mtime
        except FileNotFoundError:
            return
        if mt == self.rules_mtime:
            return
        self.rules_mtime = mt
        try:
            new = json.loads(self.rules_file.read_text(encoding="utf-8"))
            values = config_mod.rule_values(new.get("env") or {})
        except (OSError, ValueError, AttributeError) as e:
            self.log.event("settings_error", error=f"rules not applied: {e}"[:200])
            return
        c = self.cfg
        changed = {}
        for k, v in values.items():
            old = getattr(c, k)
            if old != v:
                changed[k] = (old, v)
                setattr(c, k, v)
        if not changed:
            return
        for k in ("max_buy_price", "min_buy_price", "exit_edge"):
            if k in changed:
                setattr(self.settings, k, getattr(c, k))
        if {"jump_threshold", "jump_window_s", "jump_cooldown_s"} & set(changed):
            for g in self.guards.values():
                g.threshold, g.window_s, g.cooldown_s = c.jump_threshold, c.jump_window_s, c.jump_cooldown_s
        if {"stream", "tick_log"} & set(changed) and not c.dry_run:
            if self.feed is not None:          # start the feed again with the new choice
                try:
                    self.feed.stop()
                except Exception:
                    pass
                self.feed = None
                scanner.FEED = None
            self.start_feed()
        if c.auto_markets and self.PICK_FIELDS & set(changed):
            self.last_scan = 0.0               # pick the markets again with the new rules
        def txt(v):
            if isinstance(v, str):
                return (v[:40] + "...") if len(v) > 40 else (v or "built-in list")
            return f"{v:g}" if isinstance(v, float) else str(v)
        self.log.event("rules_changed", **{k: f"{txt(a)} -> {txt(b)}" for k, (a, b) in changed.items()},
                       note="Rules window, applied while running")
        self.write_status("paused" if self.paused else "running")

    def check_live_settings(self):
        """Settings changed in the panel while running (Apply): bankroll, stop-loss, position stop
        and run time take effect from the next cycle, without a restart."""
        try:
            mt = self.settings_file.stat().st_mtime
        except FileNotFoundError:
            return
        if mt == self.settings_mtime:
            return
        self.settings_mtime = mt
        try:
            new = json.loads(self.settings_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            self.log.event("settings_error", error=f"could not read live_settings.json: {e}"[:200])
            return
        c = self.cfg
        before = {"bankroll": c.bankroll, "max_markets": c.max_markets, "reserve": c.reserve,
                  "hedge_after_s": c.hedge_after_s, "back_ticks": c.back_ticks,
                  "max_market_usd": c.max_market_usd,
                  "max_loss": c.max_loss, "position_stop": c.position_stop or "off",
                  "run_for_s": c.run_for_s}
        try:
            stop = str(new.get("stop_loss") or c.stop_loss or "10%")
            config_mod.stop_loss_usd(stop, 100.0)
            pstop = str(new.get("position_stop", c.position_stop) or "").strip()
            if pstop.lower() == "off":
                pstop = ""
            config_mod.position_stop_price(pstop, 0.5)
            bank = str(new.get("bankroll", "")).strip().lower()
            if bank == "all":
                if self.client is None:
                    raise ValueError("Whole balance needs the live account")
                base = self.whole_balance()
            elif bank:
                base = float(bank.replace("$", "").replace(",", "."))
                if base < 5:
                    raise ValueError("bankroll under $5")
            else:
                base = c.bankroll
            if new.get("hedge_after_min") not in (None, ""):
                hm = float(new["hedge_after_min"])
                if hm < 0:
                    raise ValueError("hedge after must be 0 (off) or more minutes")
                c.hedge_after_s = hm * 60
            if new.get("back_ticks") not in (None, ""):
                bt = float(new["back_ticks"])
                if bt != int(bt) or not 0 <= bt <= 5:
                    raise ValueError("back off must be 0 to 5 ticks")
                c.back_ticks = int(bt)
                self.settings.back_ticks = c.back_ticks
            if new.get("max_markets") not in (None, ""):
                markets = int(float(new["max_markets"]))
                if markets < 1:
                    raise ValueError("max markets must be 1 or more")
                c.max_markets = markets
        except ValueError as e:
            self.log.event("settings_error", error=f"not applied: {e}"[:200])
            return
        for k, v in config_mod.live_sizing(base, c.max_markets, stop).items():
            setattr(c, k, v)
        c.stop_loss, c.position_stop, c.bankroll_all = stop, pstop, bank == "all"
        self.settings.max_market_usd = c.max_market_usd
        if "run_for_s" in new:
            secs = float(new.get("run_for_s") or 0)
            c.run_for_s = 0.0 if secs <= 0 else (time.time() - self.started_at) + secs
        after = {"bankroll": c.bankroll, "max_markets": c.max_markets, "reserve": c.reserve,
                 "hedge_after_s": c.hedge_after_s, "back_ticks": c.back_ticks,
                 "max_market_usd": c.max_market_usd,
                 "max_loss": c.max_loss, "position_stop": c.position_stop or "off",
                 "run_for_s": c.run_for_s}
        changed = {k: f"{before[k]:g} -> {after[k]:g}" if isinstance(after[k], float)
                   else f"{before[k]} -> {after[k]}" for k in after if before[k] != after[k]}
        if c.auto_markets and ({"bankroll", "max_markets", "max_market_usd"} & set(changed)):
            self.last_scan = 0.0               # pick and split the money again with the new settings
        if "run_for_s" in changed:
            secs = float(new.get("run_for_s") or 0)
            changed["run_for_s"] = "until Stop" if secs <= 0 else f"{secs / 3600:g} h from now"
        self.log.event("settings_changed", **changed,
                       note="applied while running")
        self.write_status("paused" if self.paused else "running")

    simulated = False          # watch mode (watch.py): market sells go to its own simulated kill_sell

    def can_sell(self) -> bool:
        return self.client is not None or self.simulated

    def read_book(self, info: pm.MarketInfo) -> Book:
        return Book.from_raw(pm.order_book(info.yes_token))

    def check_hedges(self, pos: dict[str, float], books: dict):
        """Hedge rule (HEDGE_AFTER_MIN): shares from a fill are offered at entry + 1c first; if they
        are still held after that many minutes, sell them at market (same as buying the other
        token and merging). In a backtest of 4,509 fills this halved the worst 1% of losses
        (-26c -> -13c a share) and lifted the average from -0.52c to -0.30c a share."""
        now = time.time()
        self.close_holds(pos, now)
        before = dict(self.held_since)
        for token in [t for t in self.held_since if pos.get(t, 0.0) < 0.01]:
            self.held_since.pop(token)
            self.passive_exit.pop(token, None)
            self.hedge_wait.discard(token)
        for token in [t for t, ts in self.fill_time.items() if pos.get(t, 0.0) < 0.01 and now - ts > 600]:
            self.fill_time.pop(token)          # the positions feed can lag a fill by a minute or so
        holds = self.state.data.get("holds") or {}
        for cid, info in list(self.infos.items()):
            book = books.get(cid)
            for token, name in ((info.yes_token, "YES"), (info.no_token, "NO")):
                size = pos.get(token, 0.0)
                if size < 0.01:
                    continue
                since = min(self.held_since.setdefault(token, now), self.fill_time.get(token, now))
                if f"{info.slug}|{name}" in self.no_hedge:
                    continue                       # "Don't hedge" from the panel: keep holding
                if book is None:
                    continue
                bid = book.best_bid if name == "YES" else (
                    None if book.best_ask is None else round(1 - book.best_ask, 6))
                if bid is None or bid <= 0:
                    continue
                if now - self.pos_stop_fired.get(token, 0) < self.POS_STOP_REFIRE_S:
                    continue
                entry = self.entry.get(token)
                if size < (info.min_order or 5) and entry and bid >= entry + self.cfg.exit_edge - 1e-9:
                    # Under Polymarket's 5-share minimum no resting exit sell can be placed (Dec 4: 4
                    # SHA-256 shares bought at 0.13 saw 0.14 but were hedged at 0.11): sell them at
                    # the bid as soon as it pays entry + EXIT_EDGE.
                    self.pos_stop_fired[token] = now
                    self.log.event("small_exit", market=info.slug, token=name, size=round(size, 4),
                                   entry=round(entry, 4), bid=round(bid, 4),
                                   note="under the 5-share order minimum: sold at the bid once it "
                                        "paid entry + the exit edge")
                    if self.can_sell():
                        row = {"token_id": token, "condition_id": cid, "slug": info.slug, "outcome": name,
                               "size": size, "price": bid}
                        self.kill_sell(row, {cid: info.protocol}, event="exit_sell")
                    continue
                if token in holds and self.cfg.hold_drop_pct > 0 and now - since < self.cfg.hold_max_s:
                    # A big-drop hold stays on until the resting sell fills or HOLD_MAX_H passes,
                    # even when the bid comes back part of the way (Dec 5: Amazon NO bought at 0.28
                    # was held, then sold at 0.23 an hour later once the drop was under 20%).
                    holds[token]["last_bid"] = round(bid, 4)
                    self.pos_stop_until[cid] = max(self.pos_stop_until.get(cid, 0), since + self.cfg.hold_max_s)
                    self.save_cooldowns()
                    continue
                if self.cfg.hedge_after_s <= 0 or now - since < self.cfg.hedge_after_s:
                    continue
                # v1.49: price our whole size against the book, not just the best bid (Dec 9: 57 Russian
                # warhead shares bought at 0.18 saw a 0.15 bid, 17% under, but the sweep averaged
                # 0.1175, 35% under: -$3.56 instead of about -$1.71).
                tick = info.tick or 0.01
                floor = max(tick, math.floor((bid - self.cfg.hedge_max_slip) / tick + 1e-9) * tick)
                floor = round(floor, 6)
                walk = walk_price(book, name, size, floor)
                walked = walk[0] if walk else bid
                drop = (entry - walked) / entry if entry else 0.0
                if self.cfg.hold_drop_pct > 0 and drop >= self.cfg.hold_drop_pct - 1e-9 \
                        and now - since < self.cfg.hold_max_s:
                    # Big-drop hold: research (Dec 4, 7,515 replayed fills) found that after a drop of
                    # 20%+ from entry the price comes back about half way: selling at market lost
                    # 8-20c a share vs 2-11c holding, and holding did worse only 10-25% of the time.
                    # Keep the shares (the resting exit sell stays); sell at market after HOLD_MAX_H.
                    self.passive_exit.pop(token, None)   # the hold keeps its entry + edge sell
                    self.pos_stop_until[cid] = max(self.pos_stop_until.get(cid, 0), since + self.cfg.hold_max_s)
                    self.save_cooldowns()
                    holds = self.state.data.setdefault("holds", {})
                    if token not in holds:       # what the market sell would have paid now (tracking)
                        holds[token] = {"market": info.slug, "token": name, "size": round(size, 4),
                                        "entry": round(entry, 4), "bid_at_hold": round(walked, 4),
                                        "held_at": now_iso(), "t": now, "last_bid": round(bid, 4)}
                        self.state.save()
                    if token not in self.hold_logged:
                        self.hold_logged.add(token)
                        self.log.event("hedge_held", market=info.slug, token=name, size=round(size, 4),
                                       entry=round(entry, 4), bid=round(bid, 4), walked=round(walked, 4),
                                       drop=round(drop, 3),
                                       until=dt.datetime.fromtimestamp(since + self.cfg.hold_max_s,
                                                                       dt.timezone.utc).strftime("%H:%MZ"),
                                       note=f"our size would sell {drop:.0%} under entry: holding instead of selling at "
                                            f"market until the resting sell fills, or "
                                            f"{self.cfg.hold_max_s / 3600:g} h; no buys here meanwhile")
                    continue
                pw = getattr(self.cfg, "passive_exit_s", 0) or 0
                if pw > 0:
                    # v1.63: offer the shares at the best ask (no entry floor) for a while before the
                    # market sell. Dec 8-15: fills dip ~4c and mostly come back; the 17 market sells at
                    # the end of a big-drop hold landed 16c under the mid in total on thin books.
                    started = self.passive_exit.get(token)
                    if started is None:
                        self.passive_exit[token] = started = now
                        self.log.event("passive_exit", market=info.slug, token=name, size=round(size, 4),
                                       entry=round(entry, 4) if entry else None, bid=round(bid, 4),
                                       held_min=round((now - since) / 60, 1),
                                       note=f"time is up: offering at the best ask for {pw / 60:g} min, "
                                            "then selling at market")
                    if now - started < pw:
                        continue
                if walk is not None and walk[1] < 0.01:
                    # v1.65: no bid at the floor or better: a sell now can't fill. Keep the resting sell and
                    # look again every cycle (Dec 18: Moon Sweepers, best bid 0.001 under a 0.01 floor,
                    # was cancelled and re-sent about 40 times in 80 minutes).
                    if token not in self.hedge_wait:
                        self.hedge_wait.add(token)
                        self.log.event("hedge_waiting", market=info.slug, token=name, size=round(size, 4),
                                       bid=round(bid, 4), floor=floor,
                                       note="no buyer at the lowest price we may sell at: the resting sell stays, "
                                            "selling at market once there is one")
                    continue
                self.hedge_wait.discard(token)
                self.hold_logged.discard(token)
                self.pos_stop_fired[token] = now
                # like a position stop: no new buys in this market for 30 min (on Dec 3 the bot
                # bid again in the SpaceX market seconds after hedging out of it)
                self.pos_stop_until[cid] = now + self.cfg.hedge_cooldown_s
                self.save_cooldowns()
                self.cancel_market(info, "hedge after fill")
                self.log.event("hedge", market=info.slug, token=name, size=round(size, 4),
                               entry=round(entry, 4) if entry else None, bid=round(bid, 4),
                               walked=round(walked, 4), floor=floor,
                               sellable=round(walk[1], 2) if walk else None,
                               held_min=round((now - since) / 60, 1),
                               result=round((walked - entry) * size, 2) if entry else None,
                               note=f"not sold at entry + 1c in time: selling at market, not under {floor:g} "
                                    "(the rest keeps its resting sell); "
                                    f"no buys here for {self.cfg.hedge_cooldown_s / 60:g} min")
                if self.can_sell():
                    row = {"token_id": token, "condition_id": cid, "slug": info.slug, "outcome": name,
                           "size": size, "price": bid}
                    self.kill_sell(row, {cid: info.protocol}, event="hedge_sell", floor=floor)
                pos[token] = 0.0
        if self.held_since != before:
            self.state.data["held_since"] = {k: round(v, 1) for k, v in self.held_since.items()}
            self.state.save()

    def close_holds(self, pos: dict[str, float], now: float):
        """Big-drop hold tracking: once a held position is gone, compare what its shares were sold
        for (our last sell fill, else the last bid seen) with what the market sell at hold time would
        have paid. One row per hold in holds.csv and a "hold_result" event, for evaluating the rule."""
        holds = self.state.data.get("holds") or {}
        gone = [t for t in holds if pos.get(t, 0.0) < 0.01]
        for token in gone:
            h = holds.pop(token)
            px = self.fill_px.get(token)
            if px and px[1] == "SELL" and px[0] >= h.get("t", 0) - 1:
                exit_px, how = px[2], "sold"
            else:
                exit_px, how = h.get("last_bid"), "last bid seen"
            saved = round((exit_px - h["bid_at_hold"]) * h["size"], 4) if exit_px is not None else None
            row = {"held_at": h.get("held_at"), "closed_at": now_iso(), "market": h["market"],
                   "token": h["token"], "size": h["size"], "entry": h["entry"],
                   "bid_at_hold": h["bid_at_hold"], "exit_price": exit_px, "exit_from": how,
                   "held_min": round((now - h.get("t", now)) / 60, 1), "saved_vs_market_sell": saved}
            self.log.row("holds.csv", row)
            self.log.event("hold_result", **{k: v for k, v in row.items() if k != "market"},
                           market=h["market"])
        if gone:
            self.state.save()

    def run_kill_file(self):
        """The Kill switch pressed while this bot runs: it is signed in already, so sell right
        here instead of starting a new process (that took many seconds)."""
        try:
            self.kill_file.unlink()
        except FileNotFoundError:
            pass
        if self.client is None:
            self.log.event("kill_switch", note="not live: nothing to sell, stopping")
        else:
            try:
                self.kill_switch()
            except Exception as e:
                self.log.event("kill_sell", ok=False, error=f"kill switch failed: {e!r}"[:200])
        self.running = False

    def start_feed(self):
        """Websocket feeds (STREAM, on by default): the books of our markets, and in live mode our
        own fills, signed in with the API key the client already has. Read-only."""
        if not self.cfg.stream or self.cfg.dry_run:
            return
        try:
            from .stream import Feed, TickLog
            creds = getattr(self.client, "creds", None) if self.client is not None else None
            ticks = TickLog(self.cfg.state_dir / "ticks") if self.cfg.tick_log else None
            self.feed = Feed(log=self.log, creds=creds, ticks=ticks)
            self.feed.start()
            scanner.FEED = self.feed
        except Exception as e:
            self.feed = None
            self.log.event("feed", connected=False, error=repr(e)[:160],
                           note="live feed not available: using the REST checks")

    def sleep_slice(self) -> float:
        """How long to sleep between looks at the clock: short enough that a 0.5 s fast check
        really runs every ~0.5 s, and never longer than 0.5 s so Stop / Pause act quickly."""
        f = self.cfg.fast_check_s
        return 0.5 if f <= 0 else min(0.5, max(0.05, f / 5))

    def fast_check(self):
        """Between cycles: read the books of the markets we have buy quotes in (one batched request) and
        pull a market's quotes as soon as its mid jumps by more than JUMP_THRESHOLD, instead of waiting up
        to LOOP_S seconds for the next cycle. Uses the same jump guard, so the cooldown is the same."""
        self.last_fast = time.time()
        live = [cid for cid in self.quoting if cid in self.infos]
        if not live or self.paused:
            return
        try:
            raw = pm.order_books([self.infos[cid].yes_token for cid in live])
        except Exception as e:
            self.log.event("fast_check_error", error=str(e))
            return
        now = time.time()
        for cid in live:
            info = self.infos[cid]
            b = raw.get(info.yes_token)
            if not b:
                continue
            book = Book.from_raw(b)
            if book.mid is None:
                continue
            self.guard_mid(cid, book.mid, now, "fast check")

    def guard_mid(self, cid: str, mid: float, now: float, source: str) -> bool:
        """Feed a mid to the market's jump guard; on a jump pull its quotes. True if it jumped."""
        info = self.infos[cid]
        guard = self.guards.setdefault(cid, JumpGuard(self.cfg.jump_threshold, self.cfg.jump_window_s,
                                                      self.cfg.jump_cooldown_s))
        if guard.update(now, mid):
            return False
        why = (f"price jump, paused until "
               f"{dt.datetime.fromtimestamp(guard.paused_until, dt.timezone.utc):%H:%M}Z")
        self.log.event("skip", market=info.slug, why=why, source=source, mid=round(mid, 4))
        self.skip_reason[cid] = "price jump"
        # v1.54: a pause stops buys only; the exit sells of held shares stay on the book
        self.cancel_market(info, f"price jump ({source})", buys_only=self.holds(info), keep_manual=True)
        self.quoting.discard(cid)
        return True

    def swing_why(self, cid: str, info: pm.MarketInfo, mid: float, now: float) -> str | None:
        """Swing pause (MAX_SWING_1H): no quotes in a market while its mid ranged more than that over
        the last hour. Its history starts from Polymarket's price history the first time it is seen,
        then grows with every cycle's mid."""
        lim = self.cfg.max_swing_1h
        pump_lim = getattr(self.cfg, "pump_pct", 0)
        if not lim and not pump_lim:
            return None
        hist = self.mid_hist.get(cid)
        if hist is None:
            try:
                hist = list(pm.price_history(info.yes_token, now - 3600, now))
            except Exception as e:
                self.log.event("history_error", market=info.slug, error=str(e)[:160])
                hist = []
            self.mid_hist[cid] = hist
        hist.append((now, mid))
        while hist and hist[0][0] < now - 3600:
            hist.pop(0)
        sw = pm.swing(hist, now)
        if lim and sw > lim + 1e-9:
            return f"swing {sw * 100:.0f}c in 1h (max {lim * 100:.0f}c)"
        if pump_lim:
            # v1.50 pump pause: a move in cents misses a cheap token doubling (Dec 9: warhead YES
            # 0.10 -> 0.195 was 10c, under the 20c swing line; we bid 0.18 and were dumped on).
            # 7-day replay: 2.6% of fills, 1.2% of rewards, +$7/week (replay) to +$61 (live losses).
            tok, rise = pm.pump(hist, now)
            if rise >= pump_lim - 1e-9:
                return f"{tok} pumped {rise:.0%} over its 1h low (max {pump_lim:.0%})"
        return None

    def token_top(self, info, name: str) -> tuple:
        """(bid, ask) of one token from the live feed's Yes book, or (None, None)."""
        if self.feed is None:
            return None, None
        try:
            b, a = self.feed.top(info.yes_token)
        except Exception:
            return None, None
        if name == "YES":
            return b, a
        return (round(1 - a, 4) if a is not None else None), (round(1 - b, 4) if b is not None else None)

    def log_markouts(self, now: float | None = None):
        """Bid / ask of a token 1 s, 10 s and 60 s after one of our buys filled (data for the next
        analysis: how far the price falls right after a fill)."""
        now = now or time.time()
        due = [m for m in self.markouts if m[0] <= now]
        if not due:
            return
        self.markouts = [m for m in self.markouts if m[0] > now]
        for _t, _tok, info, name, price, after in due:
            bid, ask = self.token_top(info, name)
            self.log.event("fill_markout", market=info.slug, token=name, price=price, after_s=after,
                           bid=bid, ask=ask)

    def feed_covers_quotes(self) -> bool:
        """True when the price feed is up and has a book for every market we quote; otherwise
        the REST fast check keeps running as before."""
        f = self.feed
        return f is not None and f.ok() and all(
            f.mid(self.infos[cid].yes_token) is not None for cid in self.quoting if cid in self.infos)

    def feed_check(self) -> bool:
        """Between cycles, with the websocket feed up: act on what it shows. Returns True when the
        bot should run a full cycle now instead of sleeping on:
        - one of our orders was filled: cancel what is left of it straight away, block new buys in
          that market until the positions feed shows the shares, and start the hedge timer from
          the fill (not from when the positions feed catches up);
        - a quoted market's mid jumped: pull its quotes (same jump guard as the REST check);
        - a quoted market's mid moved a tick or more: re-quote around the new mid;
        - a held token reached its hedge time."""
        feed = self.feed
        now = time.time()
        wake = False
        by_token = {}
        for cid, info in self.infos.items():
            by_token[info.yes_token] = (cid, info, "YES")
            by_token[info.no_token] = (cid, info, "NO")
        for f in feed.pop_fills():
            hit = by_token.get(f.get("token"))
            if hit is None:
                continue
            cid, info, name = hit
            ours = f.get("order_id") in self.my_orders
            if f.get("maker") and not ours:
                continue                            # not one of the orders this bot placed
            bid, ask = self.token_top(info, name)
            if f.get("taker_size") is not None:
                self.last_taker[f.get("token")] = {"taker_size": f.get("taker_size"),
                                                   "taker_price": f.get("taker_price"), "ts": now}
            self.log.event("fill_seen", market=info.slug, token=name, side=f.get("side"),
                           size=round(f.get("size") or 0, 4), price=f.get("price"),
                           **({"taker_size": f["taker_size"]} if f.get("taker_size") is not None else {}),
                           **({"taker_price": f["taker_price"]} if f.get("taker_price") is not None else {}),
                           bid=bid, ask=ask, note="seen on the live feed: acting now")
            if f.get("side") == "BUY":
                for after in (1, 10, 60):
                    self.markouts.append((now + after, f.get("token"), info, name, f.get("price"), after))
            if f.get("price") and f.get("side") in ("BUY", "SELL") and not (
                    f["side"] == "SELL" and self.fill_px.get(f["token"], (0, ""))[1] == "SELL"
                    and now - self.fill_px[f["token"]][0] < 60):     # a market sell's avg is better
                self.fill_px[f["token"]] = (now, f["side"], float(f["price"]))
            if f.get("side") == "BUY":
                self.fill_time[f["token"]] = f.get("ts", now)
                if f.get("size") and f.get("price"):
                    self.note_pending_buy(f["token"], f["size"], f["price"], now, self.last_pos)
                if cid not in self.buy_hold:
                    self.buy_hold[cid] = {"since": now, "pos": {t: self.last_pos.get(t, 0.0)
                                                                 for t in (info.yes_token, info.no_token)}}
                if ours:
                    try:
                        self.cancel([f["order_id"]])     # the unfilled rest of that order
                    except Exception as e:
                        self.log.event("cancel_error", market=info.slug, error=str(e)[:160])
            wake = True
        if self.paused:
            return wake
        for cid, info in list(self.infos.items()):
            mid = feed.mid(info.yes_token)
            if mid is None:
                continue
            if cid in self.quoting and self.guard_mid(cid, mid, now, "live feed"):
                continue
            last = self.quoted_mid.get(cid)
            if last is not None and abs(mid - last) >= info.tick - 1e-9 \
                    and (self.last_step is None or now - self.last_step >= self.cfg.stream_requote_s):
                wake = True
            if self.cfg.fill_risk and cid in self.quoting and self.queue_thinned(cid, info) \
                    and (self.last_step is None or now - self.last_step >= self.cfg.stream_requote_s):
                wake = True                    # v1.61: re-decide that bid now (move back or pull)
        if self.cfg.hedge_after_s > 0:
            for token in set(self.held_since) | set(self.fill_time):
                start = min(self.held_since.get(token, now), self.fill_time.get(token, now))
                due = start + self.cfg.hedge_after_s
                if now >= due and (self.last_step or 0) < due:
                    wake = True
        return wake

    def step(self):
        self.load_blocked()
        self.check_resume()
        self.refresh_infos()
        now = time.time()
        self.last_step = now
        if self.feed is not None:
            self.feed.watch([t for i in self.infos.values() for t in (i.yes_token, i.no_token)],
                            list(self.infos), extra=self.watch_extra)
        cash = self.cash()
        pos = self.positions()
        self.prev_pos, self.last_pos = self.last_pos, dict(pos)
        available = min(cash, self.cfg.bankroll) - self.cfg.reserve
        mids: dict[str, float] = {}
        books: dict[str, Book] = {}
        for cid, info in self.infos.items():
            try:
                books[cid] = self.read_book(info)
                if books[cid].mid is not None:
                    mids[cid] = books[cid].mid
            except Exception as e:
                self.log.event("book_error", market=info.slug, error=str(e))

        self.last_books = books
        if self.client is not None:
            self.note_live_fills(pos, mids)
        try:
            self.data.markouts(self.token_mid, self.taker_wallet)
        except Exception as e:
            self.log.event("data_error", error=repr(e)[:200])
        tick_s = now - self.last_tick if self.last_tick else 0.0
        self.last_tick = now
        try:
            self.count_market_sells()
            if self.client is not None and now - self.last_scoring >= SCORING_EVERY_S:
                self.check_scoring(now)
        except Exception as e:
            self.log.event("data_error", error=repr(e)[:200])

        if self.client is not None and not self.balance_seeded:
            self.seed_balance(cash, now)
        if self.client is not None and now - self.last_balance >= self.cfg.balance_every_s:
            self.check_balance(cash, now)

        # Stop-loss on marked equity. Reward payouts land in the wallet as cash; they are taken
        # out here so they don't give the stop-loss extra room (Dec 4: $6.34 room of a $2.50 limit).
        eq = self.equity(cash, pos, mids) + self.pending_value(pos)
        if not self.cfg.dry_run:
            if "start_equity" not in self.state.data:
                self.state.data.update(start_equity=eq, started=now_iso())
                self.state.save()
                self.log.event("baseline", equity=round(eq, 4))
            drawdown = eq - self.state.data["start_equity"]
            self.log.row("equity.csv", {"ts": now_iso(), "cash": round(cash, 4), "equity": round(eq, 4),
                                        "pnl": round(drawdown, 4)})
            drawdown -= sum(self.payouts.values())
            if not self.stop_loss_waits(drawdown, eq) and self.stop_loss_check(drawdown, eq, pos):
                return

        self.position_actions(pos, books)
        self.order_requests()
        self.repost_manual(pos)
        if self.cfg.position_stop:
            self.check_position_stops(pos, books)
        self.check_hedges(pos, books)

        if self.pause_file.exists():
            if not self.paused:
                self.cancel_all()
                self.paused = True
                self.log.event("paused", note="all orders cancelled; positions kept and still marked")
            return
        if self.paused:
            self.paused = False
            self.log.event("resumed")

        book_rows: list[dict] = []
        for cid, info in self.infos.items():
            if self.stop_file.exists() or self.kill_file.exists():
                return                             # v1.60: Stop acts now, not after every market
            why = self.tradable(info)
            book = books.get(cid)
            if why is None and (book is None or book.mid is None):
                why = "empty book"
            guard = self.guards.setdefault(cid, JumpGuard(self.cfg.jump_threshold, self.cfg.jump_window_s,
                                                          self.cfg.jump_cooldown_s))
            if why is None and not guard.update(time.time(), book.mid):
                why = f"price jump, paused until {dt.datetime.fromtimestamp(guard.paused_until, dt.timezone.utc):%H:%M}Z"
            if why is None:
                why = self.swing_why(cid, info, book.mid, now)

            if self.is_blocked(info):
                if cid not in self.blocked_logged:
                    self.blocked_logged.add(cid)
                    self.log.event("market_blocked", market=info.slug,
                                   note="blocked by hand: orders cancelled, no new buys; shares held "
                                        "are still sold")
                if self.cfg.auto_markets and cid in self.picks:
                    self.picks.remove(cid)
                    self.last_scan = 0.0           # pick another market in its place
            if why and self.tradable(info) and self.cfg.auto_markets and cid in self.picks \
                    and cid not in self.exiting:
                # Picked but can't be quoted at all (pool cut, closed, ending): give its slot to
                # the next market now instead of leaving it empty until the next scan.
                self.excluded[cid] = time.time() + 3600
                self.picks.remove(cid)
                self.log.event("replaced", market=info.slug, why=why,
                               note="left out of scans for 1 h; scanning for the next market")
                self.last_scan = 0.0
            # v1.54: a pause (jump, swing, pump) or a pool / end-date limit stops buys only: shares held
            # keep their resting exit sell (Dec 9: the pump pause cancelled RSA's "sell 60 @ 0.11" and
            # never put it back, just as the price came back to 0.11).
            sell_only = bool(why) and info.accepting_orders and book is not None and book.mid is not None \
                and self.holds(info, pos)
            if why:
                self.quoting.discard(cid)
                self.quoted_mid.pop(cid, None)
                key = skip_key(why)
                if self.skip_reason.get(cid) != key:
                    self.log.event("skip", market=info.slug, why=why,
                                   mid=round(book.mid, 4) if book is not None and book.mid is not None else None,
                                   **({"note": "sell-only: exit sells of held shares stay"} if sell_only else {}))
                    self.skip_reason[cid] = key
                self.cancel_market(info, why, buys_only=sell_only, keep_manual=True)
                if not sell_only:
                    self.bid_tokens.pop(cid, None)
                    self.data.market_tick(info.slug, tick_s, "paused", key)
                    continue
            else:
                self.skip_reason.pop(cid, None)

            params = RewardParams(info.min_size, info.max_spread, info.daily_rate)
            yes_pos, no_pos = pos.get(info.yes_token, 0.0), pos.get(info.no_token, 0.0)
            # Shares already held use up this market's budget: after a fill the bot sells them off
            # but doesn't buy more there, so a market never holds more than MAX_MARKET_USD.
            held_cost = held_value(yes_pos, no_pos, self.entry.get(info.yes_token),
                                   self.entry.get(info.no_token), book.mid)
            # With the scanner's picks, each market's money is set by how big its reward pool is
            # (scanner.allocate) and orders grow to use it; otherwise an equal MAX_MARKET_USD.
            cap = self.market_cap(cid)
            self.settings.fill_budget = self.cfg.size_by_pool and cid in self.budgets
            self.settings.max_market_usd = max(0.0, min(cap - held_cost, available))
            wanted = desired_quotes(book, params, info.tick, yes_pos, no_pos, self.settings, info.min_order,
                                    yes_entry=None if info.yes_token in self.passive_exit else self.entry.get(info.yes_token),
                                    no_entry=None if info.no_token in self.passive_exit else self.entry.get(info.no_token))
            depth_note = ""
            if self.cfg.exit_depth_mult > 0:
                floor = max(math.ceil(info.min_size * self.settings.size_mult), math.ceil(info.min_order))
                wanted, depth_note = fit_exit_depth(wanted, book, self.cfg.exit_depth_mult, floor)
            if self.no_hedge:                   # held by hand: no automatic sells of those shares
                wanted = [q for q in wanted if not (q.side == "SELL"
                                                    and f"{info.slug}|{q.token}" in self.no_hedge)]
            if sell_only or cid in self.exiting or self.pos_stop_until.get(cid, 0) > time.time() or self.state.stopped \
                    or self.stop_since is not None or self.is_blocked(info):
                # sell-only: also after a position stop, after the stop-loss, and in a market blocked by hand
                wanted = [q for q in wanted if q.side == "SELL"]
            if self.no_buy_until:              # v1.60: buys cancelled by hand stay off for a while
                tok_id = {"YES": info.yes_token, "NO": info.no_token}
                wanted = [q for q in wanted if not (q.side == "BUY" and self.no_buy_until.get(
                    f"{cid}|{tok_id[q.token]}", 0) > time.time())]
            self.fill_pred[cid], self.fill_skipped[cid] = 0.0, False
            if self.cfg.fill_risk and any(q.side == "BUY" for q in wanted):
                wanted = self.apply_fill_risk(cid, info, book, params, wanted)
            available -= sum(q.price * q.size for q in wanted if q.side == "BUY")

            tokens = {"YES": info.yes_token, "NO": info.no_token}
            mine = self.open_orders(cid)
            if self.manual_orders:
                live_ids = {str(o.get("id")) for o in mine}
                gone = [k for k, v in self.manual_orders.items() if v.get("market") == info.slug
                        and k not in live_ids]
                for k in gone:                   # filled or cancelled on Polymarket
                    self.manual_orders.pop(k, None)
                if gone:
                    self.save_manual()
                # v1.55: orders placed by hand stay as they are; a hand-placed sell holds those
                # shares, so the bot posts no exit sell of its own on that token meanwhile.
                manual = [o for o in mine if str(o.get("id")) in self.manual_orders]
                mine = [o for o in mine if str(o.get("id")) not in self.manual_orders]
                held = {str(o.get("asset_id")) for o in manual if str(o.get("side", "")).upper() == "SELL"}
                if held:
                    wanted = [q for q in wanted if not (q.side == "SELL" and tokens[q.token] in held)]
            if self.check_buy_fills(cid, mine, pos, info):
                wanted = [q for q in wanted if q.side != "BUY"]
            cancel, post = diff_orders(mine, wanted, tokens, now=time.time(),
                                       min_life_s=self.cfg.order_ttl_s / 2 + 60)
            self.cancel(cancel)
            posted = [self.post(info, q) for q in post]
            ttl = self.cfg.order_ttl_s
            for q, oid in zip(post, posted):
                if oid:
                    self.my_orders[oid] = {"cid": cid, "side": q.side, "token": tokens[q.token],
                                           "price": q.price, "size": q.size,
                                           "until": time.time() + ttl + 60 if ttl > 0 else float("inf")}
            if self.feed is not None and self.feed.ticks is not None:     # our bid, for the tick log
                for t in (info.yes_token, info.no_token):
                    self.feed.ticks.ours.pop(t, None)
                for q in wanted:
                    if q.side == "BUY":
                        self.feed.ticks.ours[tokens[q.token]] = q.price
            if any(q.side == "BUY" for q in wanted):
                self.quoting.add(cid)
            else:
                self.quoting.discard(cid)
            on_book = None
            if self.client is not None:
                # What Polymarket really has for us in this market after this cycle, so the panel
                # shows real orders rather than the ones the bot wanted.
                try:
                    raw = self.open_orders(cid)
                    on_book = [describe_order(o, tokens) for o in raw]
                    book_rows.extend(dict(r, manual=str(r.get("id")) in self.manual_orders)
                                     for r in order_rows(raw, tokens, info, book.mid))
                except Exception as e:
                    self.log.event("open_orders_error", market=info.slug, error=str(e)[:160])
            self.quoted_mid[cid] = book.mid
            q_ours = our_q(book, wanted, params)
            share = estimate_share(book, params, q_ours)
            # Exit depth: $ of bids within 2c of the best bid on the token(s) we buy or hold; the
            # thinner side when it is both. How much we could sell without a big price hit.
            sides = {q.token for q in wanted if q.side == "BUY"} | \
                ({"YES"} if yes_pos > 0.01 else set()) | ({"NO"} if no_pos > 0.01 else set())
            depth = min((exit_depth(book, t) for t in sides), default=None)
            depth1 = min((exit_depth(book, t, 0.01) for t in sides), default=None)
            side_txt, side_why = sides_info(book, params, info.tick, yes_pos, no_pos, self.settings,
                                            info.min_order, wanted)
            # Shares at our buy price and the 3 ticks under it (incl. ours once resting): queue ahead
            # of us and the cushion under us, for the next fills analysis.
            levels = {q.token: level_sizes(book, q.token, q.price, info.tick) for q in wanted if q.side == "BUY"}
            self.log.event("quote", market=info.slug, mid=round(book.mid, 4), pos_yes=yes_pos, pos_no=no_pos,
                           quotes=[f"{q.side} {q.token} {q.size:g}@{q.price:g}" for q in wanted],
                           cancelled=len(cancel), posted=len(post), ok=sum(1 for p in posted if p),
                           est_share=round(share, 3), est_reward_day=round(share * info.daily_rate, 2),
                           min_size=info.min_size,
                           pool_day=round(info.daily_rate, 2),
                           sides=side_txt, sides_why=depth_note or side_why,
                           book_depth=round(scanner.book_depth(book), 2),
                           **({"exit_depth": round(depth, 2)} if depth is not None else {}),
                           **({"exit_depth_1c": round(depth1, 2)} if depth1 is not None else {}),
                           **({"yes_entry": round(self.entry[info.yes_token], 4)} if yes_pos > 0.01
                              and self.entry.get(info.yes_token) else {}),
                           **({"no_entry": round(self.entry[info.no_token], 4)} if no_pos > 0.01
                              and self.entry.get(info.no_token) else {}),
                           **({"on_book": on_book} if on_book is not None else {}),
                           **({"levels": levels} if levels else {}),
                           mode=self.mode)
            buys = [q for q in wanted if q.side == "BUY"]
            self.bid_tokens[cid] = {tokens[q.token] for q in buys}
            state = "sell" if not buys else ("two" if len({q.token for q in buys}) > 1 else "one")
            self.data.market_tick(
                info.slug, tick_s, state, est_day=share * info.daily_rate if buys else 0.0,
                size=sum(q.size for q in buys) / len(buys) if buys else None,
                dist_c=sum(abs((q.price if q.token == "YES" else 1 - q.price) - book.mid) for q in buys)
                * 100 / len(buys) if buys else None,
                pred_loss_day=self.fill_pred.get(cid, 0.0) if buys else 0.0,
                risk_skip=self.fill_skipped.get(cid, False))

        if self.client is not None:
            self.save_open_orders(book_rows)
            self.own_orders = book_rows
        if self.client is not None and time.time() - self.last_rewards > REWARDS_EVERY_S:
            self.log_rewards()

    def save_open_orders(self, rows: list[dict]):
        """state/open_orders.json: every order Polymarket has resting for us after this cycle, for
        the panel's Orders tab. Written to a temp file first so the panel never reads half a file."""
        path = self.cfg.state_dir / "open_orders.json"
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": time.time(), "orders": rows}), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            self.log.event("open_orders_error", error=str(e)[:160])

    def log_rewards(self):
        """Today's and yesterday's rewards so far (Polymarket's days are UTC), every minute; an
        event is logged only when the answer changed. Also notes reward payouts to the wallet."""
        self.last_rewards = time.time()
        today = dt.datetime.now(dt.timezone.utc).date()
        for day in (today - dt.timedelta(days=1), today):
            try:
                r = self.client.get_total_earnings_for_user_for_day(day.isoformat())
            except Exception as e:
                self.log.event("rewards_error", error=str(e)[:200])
                continue
            key = json.dumps(r, sort_keys=True, default=str)
            if self.reward_seen.get(day.isoformat()) != key:
                self.reward_seen[day.isoformat()] = key
                self.log.event("rewards", date=day.isoformat(), data=r)
            self.log_rewards_markets(day.isoformat())
        self.check_payouts()

    def log_rewards_markets(self, day: str):
        """v1.57: the day's rewards per market (Polymarket's own split), logged when it changes,
        for the Results tab's P&L by market."""
        try:
            rows = self.client.get_earnings_for_user_for_day(day)
        except Exception as e:
            self.log.event("rewards_error", error=str(e)[:200], what="per market")
            return
        for cid, info in self.infos.items():
            self.slug_of[cid] = info.slug
        markets: dict[str, dict] = {}
        for r in rows or []:
            cid = str(r.get("condition_id") or "")
            try:
                usd = float(r.get("earnings") or 0)
            except (TypeError, ValueError):
                continue
            if not cid or usd <= 0:
                continue
            m = markets.setdefault(cid, {"slug": self.slug_of.get(cid, ""), "earnings": 0.0})
            m["earnings"] = round(m["earnings"] + usd, 6)
        key = json.dumps(markets, sort_keys=True)
        if markets and self.rewards_markets_seen.get(day) != key:
            self.rewards_markets_seen[day] = key
            self.log.event("rewards_markets", date=day, markets=markets)

    def sale_kind(self, token_id: str, side: str) -> str:
        """v1.59: how a sell was made, for fill_outcomes.csv."""
        if side != "SELL":
            return ""
        t, ev = self.sell_kind.get(token_id, (0.0, ""))
        if time.time() - t > 300:
            return "exit sell"
        return {"hedge_sell": "hedge", "kill_sell": "kill switch", "position_stop_sell": "position stop",
                "manual_close": "closed by hand", "exit_sell": "exit sell (market, under 5 shares)"}.get(ev, ev)

    def count_market_sells(self):
        """v1.59: market sells on the tokens our bids rested on since the last cycle (live feed),
        and buys of the other token, into markets_daily (fill share = our fills / these)."""
        if self.feed is None or not self.feed.ok():
            self.last_print_counts = None
            return
        with self.feed.lock:
            now_counts = {t: list(c) for t, c in self.feed.print_counts.items()}
        prev, self.last_print_counts = self.last_print_counts, now_counts
        if prev is None:
            return
        delta = lambda t, i: max(0, now_counts.get(t, [0, 0])[i] - prev.get(t, [0, 0])[i])
        for cid, toks in self.bid_tokens.items():
            info = self.infos.get(cid)
            if info is None or not toks:
                continue
            other = {info.yes_token: info.no_token, info.no_token: info.yes_token}
            sells = sum(delta(t, 0) for t in toks)
            opp = sum(delta(other.get(t, ""), 1) for t in toks)
            self.data.sells_seen(info.slug, sells, opp)

    def check_scoring(self, now: float):
        """v1.59: ask Polymarket which of our resting orders are earning rewards (once a minute)."""
        from py_clob_client_v2.clob_types import OrdersScoringParams
        secs = now - self.last_scoring if self.last_scoring else SCORING_EVERY_S
        self.last_scoring = now
        rows = [r for r in self.own_orders if r.get("id")]
        if not rows:
            return
        ans = self.client.are_orders_scoring(OrdersScoringParams(orderIds=[str(r["id"]) for r in rows]))
        if not isinstance(ans, dict):
            return
        self.data.scoring([(r.get("market", ""), str(r["id"]), r.get("side"), r.get("token"), r.get("price"),
                            r.get("size"), bool(ans.get(str(r["id"])))) for r in rows], secs, now)

    def token_mid(self, cid: str, token: str) -> float | None:
        """A token's mid now (markouts): from the live feed, else the order book."""
        info = self.infos.get(cid)
        if info is None:
            info = pm.market_info(cid)
        tid = info.yes_token if token == "YES" else info.no_token
        if self.feed is not None and self.feed.ok():
            m = self.feed.mid(tid)
            if m is not None:
                return round(m, 4)
        b = self.last_books.get(cid) if cid in self.infos else None
        if b is None or b.mid is None:
            b = Book.from_raw(pm.order_book(info.yes_token))
        if b.mid is None:
            return None
        return round(b.mid if token == "YES" else 1 - b.mid, 4)

    def taker_wallet(self, cid: str, fill_id: str, token: str = "", price=None, size=None) -> str | None:
        """The wallet that took our order (markouts): the trade on the market's tape closest to the
        fill in time, price and size."""
        rows = pm.recent_trades(cid, since=float(fill_id.split("-")[0]) / 1000 - 600, max_pages=1)
        return match_taker(rows, float(fill_id.split("-")[0]) / 1000, token, price, size)

    def check_payouts(self):
        """Reward payouts sent to the wallet since this session's baseline (kept out of the stop-loss)."""
        if not self.cfg.funder:
            return
        try:
            start = dt.datetime.fromisoformat(str(self.state.data.get("started", "")).replace("Z", "+00:00"))
        except ValueError:
            return
        try:
            rows = history.fetch_reward_payouts(self.cfg.funder)
        except Exception as e:
            self.log.event("payouts_error", error=str(e)[:200])
            return
        for r in rows:
            tx = str(r.get("transaction_hash") or r.get("timestamp"))
            try:
                usdc = float(r.get("usdc_size") or r.get("usdcSize") or 0)
                ts = float(r.get("timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if ts >= start.timestamp() and usdc > 0 and tx not in self.payouts:
                self.payouts[tx] = usdc
                self.log.event("payout", usdc=round(usdc, 4), at=dt.datetime.fromtimestamp(
                    ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    note="reward payout to the wallet: not counted toward the stop-loss")

    @property
    def mode(self) -> str:
        return "dry" if self.cfg.dry_run else "live"

    def write_status(self, state: str, **extra):
        """state/bot_status.json, read by control_panel.py. Rewritten every loop."""
        data = {"state": state, "pid": os.getpid(), "mode": self.mode, "started": self.started_at,
                "updated": time.time(), "duration": self.cfg.run_for_s, "loop_s": self.cfg.loop_s,
                "cycles": self.cycles, "markets": len(self.infos), "error": self.last_error,
                "bankroll": self.cfg.bankroll, "max_loss": self.cfg.max_loss,
                "deposits": self.state.data.get("deposits", 0.0),
                "hedge_after_s": self.cfg.hedge_after_s, "hold_max_s": self.cfg.hold_max_s,
                "version": BOT_VERSION, **extra}
        if os.getenv("BOT_IN_DOCKER"):   # docker-compose.yml: the panel checks the container, not the pid
            data["docker"] = True
        try:
            tmp = self.status_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            tmp.replace(self.status_file)
        except OSError:
            pass

    def run(self):
        self.check_resume()
        if self.state.stopped and self.cfg.dry_run:
            self.write_status("stop_loss")
            raise SystemExit("Bot is stopped by the stop-loss. Press Start in the panel to start again.")
        # Live after a stop-loss without the panel's Start: no buys, only selling what is held
        # (the bot stops by itself once nothing is held).
        for f in (self.stop_file, self.kill_file, self.settings_file, self.rules_file):   # leftovers must not act now
            try:
                f.unlink()
            except FileNotFoundError:
                pass
        self.log.event("start", mode=self.mode, auto_markets=self.cfg.auto_markets,
                       markets=[] if self.cfg.auto_markets else
                       [m.get("name", m["condition_id"]) for m in self.cfg.markets])

        def _stop(*_):
            self.running = False
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
        self.start_feed()
        try:
            while self.running:
                t0 = time.time()
                if self.kill_file.exists():
                    self.run_kill_file()
                    break
                self.check_live_settings()
                self.check_live_rules()
                if self.stop_file.exists():
                    self.log.event("stop_requested", note="stop file found")
                    break
                if self.cfg.run_for_s and t0 - self.started_at >= self.cfg.run_for_s:
                    self.log.event("run_for_elapsed", seconds=self.cfg.run_for_s)
                    break
                self.write_status(self.run_state())
                if not self.live_region_gate():
                    if not self.running:
                        break
                    self.cycles += 1
                    time.sleep(min(5.0, self.cfg.loop_s))
                    continue
                try:
                    self.step()
                    self.last_error = ""
                except Exception as e:
                    self.last_error = repr(e)
                    self.log.event("step_error", error=repr(e))
                self.cycles += 1
                self.write_status(self.run_state())
                # sleep in short slices so Stop / Pause from the panel act within a second
                end = t0 + max(1.0, self.cfg.loop_s)
                self.last_fast = time.time()
                while self.running and time.time() < end:
                    if self.markouts:
                        try:
                            self.log_markouts()
                        except Exception as e:
                            self.log.event("markout_error", error=repr(e)[:200])
                    if self.stop_file.exists() or self.kill_file.exists() \
                            or self.pause_file.exists() != self.paused or self.settings_pending():
                        break                  # new settings: apply them and re-quote right away
                    if self.feed is not None and (self.feed.ok() or self.feed.ok("user")):
                        try:
                            if self.feed_check():
                                break          # a fill, a move or a hedge due: full cycle now
                        except Exception as e:
                            self.log.event("feed_check_error", error=repr(e)[:200])
                        if self.feed_covers_quotes():
                            self.feed.wake.wait(min(self.sleep_slice(), max(0.0, end - time.time())))
                            self.feed.wake.clear()
                            continue
                    if self.cfg.fast_check_s > 0 and time.time() - self.last_fast >= self.cfg.fast_check_s \
                            and end - time.time() > 0.5:
                        try:
                            self.fast_check()
                        except Exception as e:
                            self.log.event("fast_check_error", error=repr(e))
                    time.sleep(min(self.sleep_slice(), max(0.0, end - time.time())))
        finally:
            self.shutdown()

    def shutdown(self):
        """v1.60: cancel every order first, with the deposit check alongside it (both are network
        calls: they used to run one after the other, the cancel last), then say "stopped"."""
        from concurrent.futures import ThreadPoolExecutor

        def cancel():
            if self.client is not None:
                self.client.cancel_all()
                self.log.event("shutdown", note="cancelled all open orders")
                self.mark_manual_for_repost()

        with ThreadPoolExecutor(max_workers=2) as ex:
            jobs = [ex.submit(cancel), ex.submit(self.final_transfer_check)]
            if self.feed is not None:
                self.feed.stop()
            try:
                self.data.flush()
            except Exception as e:
                self.log.event("data_error", error=repr(e)[:200])
            for j, what in zip(jobs, ("shutdown_error", "activity_error")):
                try:
                    j.result()
                except Exception as e:
                    self.log.event(what, error=str(e)[:160])
        if self.refused:
            self.write_status("crashed", error=self.last_error)
        else:
            self.write_status("stop_loss" if self.state.stopped else "stopped")
        try:
            self.stop_file.unlink()
        except FileNotFoundError:
            pass


SCORING_EVERY_S = 60.0
MANUAL_CANCEL_MIN = 30.0        # v1.60: a bot buy cancelled from the Orders tab stays off this long


def match_taker(rows: list[dict], ts: float, token: str, price=None, size=None) -> str:
    """v1.57: the taker's wallet for one of our fills, from the market's trade tape. The bot notes a
    fill when the positions change, up to a minute or two after the trade, so the best match by
    time, then the same outcome, price and size, wins."""
    best, score = None, None
    for r in rows:
        try:
            t = float(r.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if t > ts + 30 or ts - t > 300:
            continue
        sc = ts - t if t <= ts else (t - ts) * 2
        if token and str(r.get("outcome", "")).upper() not in ("", token.upper()):
            sc += 1000
        try:
            if price is not None and abs(float(r.get("price")) - float(price)) > 0.011:
                sc += 300
            if size is not None and abs(float(r.get("size")) - float(size)) > 0.5:
                sc += 60
        except (TypeError, ValueError):
            pass
        if score is None or sc < score:
            best, score = r, sc
    return str(best.get("proxyWallet") or best.get("proxy_wallet") or "") if best else ""


def skip_key(why: str) -> str:
    """One "skip" event per kind of pause, not one per cycle as the numbers in the text change."""
    w = why.lower()
    for k in ("pumped", "swing", "price jump"):
        if k in w:
            return k
    return why.split(",")[0]


def _bot_version() -> str:
    """The exe's version ("1.34") when packaged, "" from source. In Docker the exe's
    build_version.txt is copied next to rewards_bot/ (the updater is not in the image)."""
    try:
        import updater
        v = updater.running_version()
        if v:
            return v
    except Exception:
        pass
    try:
        path = Path(__file__).resolve().parent.parent / "build_version.txt"
        return path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""


BOT_VERSION = _bot_version()


def held_value(yes_pos: float, no_pos: float, yes_entry, no_entry, mid: float) -> float:
    """What the shares held in one market cost (average buy price; the mid if unknown)."""
    return (yes_pos * (yes_entry if yes_entry else mid)
            + no_pos * (no_entry if no_entry else 1 - mid))


def order_rows(orders: list, tokens: dict, info, mid) -> list[dict]:
    """One dict per open order for the Orders tab: market, token, side, price, shares (total and
    filled), distance from the mid in cents (on the YES scale) and whether it sits in the reward band."""
    names = {v: k for k, v in tokens.items()}
    rows = []
    for o in orders:
        try:
            price = float(o.get("price", 0))
            size = float(o.get("original_size", 0) or 0)
            filled = float(o.get("size_matched", 0) or 0)
        except (TypeError, ValueError):
            continue
        token = names.get(str(o.get("asset_id"))) or str(o.get("outcome", "?")).upper()
        row = {"market": info.slug, "cid": info.condition_id, "token": token,
               "side": str(o.get("side", "?")).upper(), "price": price, "size": size, "filled": filled,
               "created": o.get("created_at"), "expires": o.get("expiration"), "id": o.get("id")}
        if mid is not None:
            yes_price = price if token == "YES" else 1 - price
            dist = round(abs(yes_price - mid) * 100, 2)
            row["mid"] = round(mid, 4)
            row["dist_c"] = dist
            row["in_band"] = bool(info.max_spread) and dist <= info.max_spread + 1e-9
        rows.append(row)
    return rows


def describe_order(o: dict, tokens: dict) -> str:
    """'BUY YES 20@0.15' for an open order from the CLOB (size still open)."""
    side = str(o.get("side", "?")).upper()
    names = {v: k for k, v in tokens.items()}
    outcome = names.get(str(o.get("asset_id"))) or str(o.get("outcome", "?")).upper()
    try:
        left = float(o.get("original_size", 0)) - float(o.get("size_matched", 0) or 0)
        price = float(o.get("price", 0))
        return f"{side} {outcome} {left:g}@{price:g}"
    except (TypeError, ValueError):
        return f"{side} {outcome}"


def scan(cfg: config_mod.Config, top: int = 25, budget: float = 50.0):
    """Rank rewarded markets by estimated $/day for a two-sided quote at min size within `budget`."""
    rows = []
    for m in pm.rewards_markets(pages=2)[:400]:
        rate = sum(float(c.get("rate_per_day") or 0) for c in m.get("rewards_config") or [])
        if rate < cfg.min_daily_rate:
            continue
        try:
            book = Book.from_raw(pm.order_book(m["tokens"][0]["token_id"]))
        except Exception:
            continue
        if book.mid is None:
            continue
        params = RewardParams(float(m["rewards_min_size"]), float(m["rewards_max_spread"]), rate)
        q = desired_quotes(book, params, 0.01, 0, 0, QuoteSettings(max_market_usd=budget))
        if len(q) < 2:
            continue
        cost = sum(x.price * x.size for x in q)
        share = estimate_share(book, params, our_q(book, q, params))
        rows.append((share * rate, cost, share, rate, book.mid, m.get("end_date", "")[:10], m["condition_id"],
                     m["market_slug"]))
    rows.sort(reverse=True)
    print(f"{'est $/day':>9} {'cost':>6} {'share':>6} {'pool':>6} {'mid':>5}  end         slug / condition_id")
    for r in rows[:top]:
        print(f"{r[0]:9.2f} {r[1]:6.2f} {r[2]:6.1%} {r[3]:6.0f} {r[4]:5.2f}  {r[5]}  {r[7][:60]}\n{'':49}{r[6]}")


def status(cfg: config_mod.Config):
    bot = Bot(cfg)
    bot.refresh_infos()
    print("cash:", bot.cash())
    pos = bot.positions()
    for info in bot.infos.values():
        print(f"\n{info.slug}  pool ${info.daily_rate:.0f}/day  min {info.min_size:g}  max spread {info.max_spread}c")
        print("  position yes/no:", pos.get(info.yes_token, 0), pos.get(info.no_token, 0))
        for o in bot.open_orders(info.condition_id):
            print("  open:", o.get("side"), o.get("price"), o.get("original_size"), "matched", o.get("size_matched"))
    if bot.client is not None:
        bot.log_rewards()
    print("\nstate:", bot.state.data)


def main(argv=None):
    argv = argv or sys.argv[1:]
    cmd = argv[0] if argv else "run"
    cfg = config_mod.load()
    if cmd == "run":
        Bot(cfg).run()
    elif cmd == "scan":
        scan(cfg)
    elif cmd == "status":
        status(cfg)
    elif cmd == "kill":
        if cfg.dry_run:
            raise SystemExit("The kill switch sells real positions: it needs live mode (DRY_RUN=false).")
        cfg.kill = True
        Bot(cfg).kill_switch()
    elif cmd == "cancel-all":
        if cfg.dry_run:
            raise SystemExit("Set DRY_RUN=false (with keys) to cancel real orders.")
        print(pm.make_client(cfg).cancel_all())
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
