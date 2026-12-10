"""Polymarket's websocket feeds, read in background threads.

- Market feed (public): the order book of every token we quote, kept up to date as Polymarket
  pushes changes, so the bot sees a move in well under a second instead of on its next REST read.
- User feed (live only, signed in with the API key the bot already derives): our own trades, so a
  fill is seen the moment it happens instead of when the positions feed catches up (up to a minute).

The feeds only read. Orders are still placed and cancelled over REST by the bot. If a feed drops,
it reconnects by itself and the bot falls back to its REST checks until it is back.
"""
from __future__ import annotations

import json
import threading
import time

MARKET_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
USER_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/user"
PING_S = 10.0          # Polymarket closes a socket that sends nothing for a while
STALE_S = 30.0         # no message for this long (and no PONG): treat the feed as down


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


class BookState:
    """One token's book from the market feed: price -> size on each side."""

    def __init__(self):
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.best_bid: float | None = None     # Polymarket also sends these on each change
        self.best_ask: float | None = None
        self.updated = 0.0
        self.seeded = 0.0                      # time of the last full snapshot (a reconnect re-sends it)

    def snapshot(self, msg: dict):
        self.bids = {_f(l.get("price")): _f(l.get("size")) for l in msg.get("bids") or msg.get("buys") or []}
        self.asks = {_f(l.get("price")): _f(l.get("size")) for l in msg.get("asks") or msg.get("sells") or []}
        self.best_bid = self.best_ask = None
        self.updated = self.seeded = time.time()

    def change(self, price: float, side: str, size: float, best_bid=None, best_ask=None):
        levels = self.bids if side.upper() in ("BUY", "BID") else self.asks
        if size <= 0:
            levels.pop(price, None)
        else:
            levels[price] = size
        self.best_bid = _f(best_bid, None) if best_bid not in (None, "") else None
        self.best_ask = _f(best_ask, None) if best_ask not in (None, "") else None
        self.updated = time.time()

    def top(self) -> tuple[float | None, float | None]:
        bid = self.best_bid if self.best_bid else max((p for p, s in self.bids.items() if s > 0), default=None)
        ask = self.best_ask if self.best_ask else min((p for p, s in self.asks.items() if s > 0), default=None)
        return bid, ask


class TickLog:
    """Trade-by-trade record of the markets we quote, for testing later whether pulling our bid
    when a sell sweeps toward it would pay (TICK_LOG). One JSON line per trade print and per change
    of the best bid / ask, with our bid price on that token at the time, in
    <state>/ticks/<UTC date>.jsonl; past days are gzipped and kept for good."""

    def __init__(self, folder):
        import pathlib
        self.dir = pathlib.Path(folder)
        self.ours: dict[str, float] = {}        # token -> our resting bid price (set by the bot)
        self.last_top: dict[str, tuple] = {}
        self.day = None
        self.fh = None
        self.lock = threading.Lock()

    def _file(self, now: float):
        import datetime as dt
        day = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
        if day != self.day:
            if self.fh is not None:
                self.fh.close()
            self.dir.mkdir(parents=True, exist_ok=True)
            self.day = day
            self.fh = open(self.dir / f"{day}.jsonl", "a", encoding="utf-8")
            self._tidy(day, now)
        return self.fh

    def _tidy(self, today: str, now: float):
        import gzip
        import shutil
        for f in self.dir.glob("*.jsonl"):
            if f.stem < today:                   # a finished day: compress it
                try:
                    with open(f, "rb") as src, gzip.open(f.with_suffix(".jsonl.gz"), "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    f.unlink()
                except OSError:
                    pass

    def write(self, rec: dict):
        now = time.time()
        rec = {"t": round(now, 3), **rec}
        tok = rec.get("token")
        if tok in self.ours:
            rec["our_bid"] = self.ours[tok]
        try:
            with self.lock:
                fh = self._file(now)
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                fh.flush()
        except OSError:
            pass

    def top(self, token: str, bid, ask):
        """Log a best bid / ask only when it changed."""
        if self.last_top.get(token) == (bid, ask):
            return
        self.last_top[token] = (bid, ask)
        self.write({"k": "top", "token": token, "bid": bid, "ask": ask})

    def trade(self, msg: dict):
        self.write({"k": "trade", "token": str(msg.get("asset_id", "")), "price": _f(msg.get("price"), None),
                    "size": _f(msg.get("size"), None), "side": str(msg.get("side", "")).upper(),
                    "ts": msg.get("timestamp")})

    def close(self):
        with self.lock:
            if self.fh is not None:
                self.fh.close()
                self.fh = None


class Feed:
    """Both feeds, plus what the bot asks of them: mids, and fills since it last looked."""

    def __init__(self, log=None, creds=None, connect=None, ticks=None):
        self.log = log
        self.ticks = ticks                   # TickLog or None (TICK_LOG)
        self.creds = creds                   # ApiCreds for the user feed (live only); never logged
        self._connect = connect              # test hook: replaces websocket.create_connection
        self.lock = threading.Lock()
        self.books: dict[str, BookState] = {}
        self.assets: list[str] = []
        self.markets: list[str] = []
        self.fills: list[dict] = []
        self.extra: list[str] = []           # v1.55: scanner candidates' tokens (books + trade prints, no wake)
        self.prints: dict[str, float] = {}   # token -> time of its last trade print on the feed
        self.print_counts: dict[str, list] = {}   # v1.59: token -> [taker sells, taker buys] of 5+ shares
        self.orders: dict[str, dict] = {}    # v1.55: our open orders from the user feed, by order id
        self.order_seen = 0.0                # last order event (PLACEMENT / UPDATE / CANCELLATION)
        self.subscribed: set[str] = set()    # tokens the open market socket is subscribed to
        self.dead: dict[str, float] = {}     # order ids we cancelled: later events for them are ignored
        self.last_msg = {"market": 0.0, "user": 0.0}
        self.up = {"market": False, "user": False}
        self.connected_at: dict[str, float] = {}   # v1.56: when each feed last (re)connected
        self.running = False
        self.threads: list[threading.Thread] = []
        self.socks: dict[str, object] = {}
        self.wake = threading.Event()        # set on a fill or a book change in a token we quote
        self.seen_trades: dict[str, float] = {}   # trade id -> when first seen (each reported once)

    # ----- what the bot reads -----
    def ok(self, which: str = "market") -> bool:
        return self.up.get(which, False) and time.time() - self.last_msg.get(which, 0) < STALE_S

    def mid(self, token: str) -> float | None:
        with self.lock:
            b = self.books.get(token)
            if b is None or not b.updated:
                return None
            bid, ask = b.top()
        if bid is None or ask is None:
            return None
        return (bid + ask) / 2

    def top(self, token: str) -> tuple[float | None, float | None]:
        with self.lock:
            b = self.books.get(token)
            return (None, None) if b is None else b.top()

    def book_raw(self, token: str) -> dict | None:
        """v1.55: a token's book from the feed in the REST /book shape, or None when the feed is
        down or has no snapshot for it yet (the scanner then reads it over HTTP)."""
        if not self.ok("market"):
            return None
        with self.lock:
            b = self.books.get(token)
            if b is None or not b.seeded:
                return None
            return {"asset_id": token,
                    "bids": [{"price": str(p), "size": str(z)} for p, z in sorted(b.bids.items()) if z > 0],
                    "asks": [{"price": str(p), "size": str(z)} for p, z in sorted(b.asks.items(), reverse=True)
                             if z > 0]}

    def quiet_since(self, tokens, since: float) -> bool:
        """v1.55: True when the feed has followed every one of `tokens` without a gap since `since`
        and printed no trade on them: their trade history can't have changed, so the scanner skips
        re-reading it. Any doubt (feed down, a reconnect, a token not followed) answers False."""
        if not self.ok("market"):
            return False
        with self.lock:
            for t in tokens:
                b = self.books.get(t)
                if b is None or not b.seeded or b.seeded > since or self.prints.get(t, 0.0) >= since:
                    return False
        return True

    def open_orders(self, condition_id: str) -> list[dict]:
        """v1.55: our open orders in a market as the user feed last reported them, in the REST
        get_orders shape."""
        with self.lock:
            return [dict(o) for o in self.orders.values() if o.get("market") == condition_id]

    def seed_orders(self, condition_id: str, orders: list[dict]):
        """Replace what the feed knows about a market's orders with a full REST read (the 30 s
        safety check and the first read of a market)."""
        with self.lock:
            for k in [k for k, o in self.orders.items() if o.get("market") == condition_id]:
                self.orders.pop(k, None)
            for o in orders:
                if o.get("id") and str(o["id"]) not in self.dead:
                    self.orders[str(o["id"])] = dict(o, market=condition_id)

    def drop_order(self, order_id: str):
        now = time.time()
        with self.lock:
            self.orders.pop(str(order_id), None)
            self.dead[str(order_id)] = now
            if len(self.dead) > 2000:
                for k in [k for k, t in self.dead.items() if now - t > 3600]:
                    self.dead.pop(k, None)

    def pop_fills(self) -> list[dict]:
        with self.lock:
            out, self.fills = self.fills, []
        return out

    # ----- subscriptions -----
    def watch(self, assets: list[str], markets: list[str], extra=()):
        """Set the tokens we quote (market feed; their changes wake the bot), the condition ids
        (user feed) and v1.55 `extra` tokens (scanner candidates: books and trade prints kept, no
        wake). A token change is sent to the open market socket as subscribe / unsubscribe frames,
        so candidates coming and going don't drop the feed; a change of markets reconnects the
        user feed."""
        assets, markets = sorted(set(assets)), sorted(set(markets))
        extra = sorted(set(extra) - set(assets))
        if assets == self.assets and markets == self.markets and extra == self.extra:
            return
        users_changed = markets != self.markets
        with self.lock:
            self.assets, self.markets, self.extra = assets, markets, extra
            keep = set(assets) | set(extra)
            for t in list(self.books):
                if t not in keep:
                    self.books.pop(t)
            for t in list(self.prints):
                if t not in keep:
                    self.prints.pop(t)
            if users_changed:
                for k in [k for k, o in self.orders.items() if o.get("market") not in markets]:
                    self.orders.pop(k, None)
        sock = self.socks.get("market")
        want = set(assets) | set(extra)
        if sock is not None and self.up.get("market"):
            add, drop = sorted(want - self.subscribed), sorted(self.subscribed - want)
            try:
                if add:
                    sock.send(json.dumps({"assets_ids": add, "operation": "subscribe"}))
                if drop:
                    sock.send(json.dumps({"assets_ids": drop, "operation": "unsubscribe"}))
                self.subscribed = want
            except Exception:
                self._close("market")            # the loop reconnects with the full list
        elif sock is not None and want != self.subscribed:
            self._close("market")
        if users_changed:
            self._close("user")

    def _close(self, kind: str):
        s = self.socks.pop(kind, None)
        try:
            if s is not None:
                s.close()
        except Exception:
            pass

    def start(self):
        if self.running:
            return
        self.running = True
        kinds = ["market"] + (["user"] if self.creds is not None else [])
        for kind in kinds:
            t = threading.Thread(target=self._loop, args=(kind,), name=f"feed-{kind}", daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        self.running = False
        if self.ticks is not None:
            self.ticks.close()
        for s in list(self.socks.values()):
            try:
                s.close()
            except Exception:
                pass

    # ----- the socket loops -----
    def _subscribe_msg(self, kind: str) -> dict | None:
        if kind == "market":
            ids = list(self.assets) + [t for t in self.extra if t not in self.assets]
            return {"assets_ids": ids, "type": "market"} if ids else None
        if not self.markets or self.creds is None:
            return None
        return {"auth": {"apiKey": self.creds.api_key, "secret": self.creds.api_secret,
                         "passphrase": self.creds.api_passphrase},
                "markets": self.markets, "type": "user"}

    def _event(self, kind: str, **kw):
        if self.log is not None:
            self.log.event(kind, **kw)

    def _loop(self, kind: str):
        backoff = 1.0
        while self.running:
            sub = self._subscribe_msg(kind)
            if sub is None:
                time.sleep(1.0)
                continue
            url = MARKET_URL if kind == "market" else USER_URL
            sock = None
            try:
                if self._connect is not None:
                    sock = self._connect(url)
                else:
                    import websocket
                    sock = websocket.create_connection(url, timeout=2.0)
                self.socks[kind] = sock
                sock.send(json.dumps(sub))
                if kind == "market":
                    self.subscribed = set(sub.get("assets_ids") or [])
                self.connected_at[kind] = time.time()
                self.up[kind] = True
                self.last_msg[kind] = time.time()
                self._event("feed", feed=kind, connected=True,
                            watching=len(sub.get("assets_ids") or sub.get("markets") or []))
                backoff = 1.0
                last_ping = time.time()
                while self.running and self.socks.get(kind) is sock:
                    if time.time() - last_ping >= PING_S:
                        sock.send("PING")
                        last_ping = time.time()
                    try:
                        raw = sock.recv()
                    except Exception as e:
                        if type(e).__name__ == "WebSocketTimeoutException":
                            continue
                        raise
                    if raw is None or raw == "":
                        if self._connect is not None and not self.running:
                            break
                        raise ConnectionError("feed closed")
                    self.last_msg[kind] = time.time()
                    if raw in ("PONG", "PING"):
                        continue
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        continue
                    for msg in data if isinstance(data, list) else [data]:
                        if isinstance(msg, dict):
                            self.handle(kind, msg)
            except Exception as e:
                if self.running and sock is not None and kind not in self.socks:
                    pass                           # watch() closed it to resubscribe: reconnect now
                elif self.running:
                    was_up = self.up[kind]
                    self.up[kind] = False
                    if was_up or backoff >= 8:
                        self._event("feed", feed=kind, connected=False, error=str(e)[:160],
                                    note="reconnecting; the bot uses its REST checks meanwhile")
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
            finally:
                self.up[kind] = False
                if self.socks.get(kind) is sock:
                    self.socks.pop(kind, None)
                try:
                    if sock is not None:
                        sock.close()
                except Exception:
                    pass

    # ----- messages -----
    def handle(self, kind: str, msg: dict):
        et = str(msg.get("event_type") or msg.get("type") or "").lower()
        if kind == "market":
            self._market(et, msg)
        else:
            self._user(et, msg)

    def _market(self, et: str, msg: dict):
        if self.ticks is not None:
            try:
                self._tick(et, msg)
            except Exception:
                pass
        with self.lock:
            if et == "last_trade_price":
                tok = str(msg.get("asset_id", ""))
                if tok in self.assets or tok in self.extra:
                    self.prints[tok] = time.time()
                if tok in self.assets and _f(msg.get("size")) >= 5:
                    c = self.print_counts.setdefault(tok, [0, 0])
                    c[0 if str(msg.get("side", "")).upper() == "SELL" else 1] += 1
            elif et == "book":
                tok = str(msg.get("asset_id", ""))
                if tok in self.assets or tok in self.extra:
                    self.books.setdefault(tok, BookState()).snapshot(msg)
                    if tok in self.assets:
                        self.wake.set()
            elif et == "price_change":
                changes = msg.get("price_changes")
                if changes is None:              # older format: one asset, "changes" list
                    changes = [dict(c, asset_id=msg.get("asset_id")) for c in msg.get("changes") or []]
                for c in changes:
                    tok = str(c.get("asset_id", ""))
                    b = self.books.get(tok)
                    if b is None:
                        continue
                    b.change(_f(c.get("price")), str(c.get("side", "")), _f(c.get("size")),
                             c.get("best_bid"), c.get("best_ask"))
                    if tok in self.assets:
                        self.wake.set()
            elif et == "best_bid_ask":
                b = self.books.get(str(msg.get("asset_id", "")))
                if b is not None:
                    b.best_bid = _f(msg.get("best_bid"), None)
                    b.best_ask = _f(msg.get("best_ask"), None)
                    b.updated = time.time()
                    if str(msg.get("asset_id", "")) in self.assets:
                        self.wake.set()

    def _tick(self, et: str, msg: dict):
        """Trade-by-trade logging (TICK_LOG) of the tokens we watch."""
        if et == "last_trade_price":
            if str(msg.get("asset_id", "")) in self.assets:
                self.ticks.trade(msg)
            return
        if et == "price_change":
            for c in msg.get("price_changes") or []:
                tok = str(c.get("asset_id", ""))
                if tok in self.assets and (c.get("best_bid") is not None or c.get("best_ask") is not None):
                    self.ticks.top(tok, _f(c.get("best_bid"), None), _f(c.get("best_ask"), None))
        elif et == "best_bid_ask":
            tok = str(msg.get("asset_id", ""))
            if tok in self.assets:
                self.ticks.top(tok, _f(msg.get("best_bid"), None), _f(msg.get("best_ask"), None))

    def _user(self, et: str, msg: dict):
        """A trade of ours. We quote as a maker, so our side is in maker_orders; a trade where we
        were the taker (a market sell) is reported with our order as the taker order."""
        if et == "order":
            self._order(msg)
            return
        if et != "trade":
            return
        status = str(msg.get("status", "")).upper()
        if status == "FAILED":
            return
        # A trade comes as MATCHED, then MINED / CONFIRMED. Take whichever arrives first and skip
        # the repeats: if the MATCHED message is lost, the next one still reports the fill (a
        # 20-share buy on Dec 3 never showed on the feed).
        tid = str(msg.get("id") or msg.get("trade_id") or "")
        if not tid:
            tid = "|".join(str(msg.get(k, "")) for k in ("taker_order_id", "asset_id", "size", "price",
                                                           "match_time"))
            tid += "|" + ",".join(str(m.get("order_id")) for m in msg.get("maker_orders") or [])
        now = time.time()
        with self.lock:
            if tid in self.seen_trades:
                return
            self.seen_trades[tid] = now
            if len(self.seen_trades) > 2000:
                for k in [k for k, t in self.seen_trades.items() if now - t > 3600]:
                    self.seen_trades.pop(k, None)
        owner = self.creds.api_key if self.creds is not None else None
        fills = []
        makers = msg.get("maker_orders") or []
        mine = [m for m in makers if owner is None or m.get("owner") in (None, owner)]
        if mine and str(msg.get("trader_side", "MAKER")).upper() != "TAKER":
            for m in mine:
                fills.append({"order_id": m.get("order_id"), "token": str(m.get("asset_id", "")),
                              "side": str(m.get("side") or _flip(msg.get("side"))).upper(),
                              "size": _f(m.get("matched_amount")), "price": _f(m.get("price")),
                              "market": msg.get("market"), "maker": True,
                              # the taker order that hit us (fills deep-dive: sweeps of 100+ shares)
                              "taker_size": _f(msg.get("size"), None), "taker_price": _f(msg.get("price"), None)})
        else:
            fills.append({"order_id": msg.get("taker_order_id"), "token": str(msg.get("asset_id", "")),
                          "side": str(msg.get("side", "")).upper(), "size": _f(msg.get("size")),
                          "price": _f(msg.get("price")), "market": msg.get("market"), "maker": False})
        now = time.time()
        with self.lock:
            for f in fills:
                if f["size"] > 0:
                    f["ts"] = now
                    self.fills.append(f)
        if fills:
            self.wake.set()


    def _order(self, msg: dict):
        """v1.55: one of our orders was placed, (partly) matched or cancelled. Kept in the REST
        get_orders shape so the bot reads the feed and the REST answer the same way."""
        oid = str(msg.get("id") or "")
        if not oid:
            return
        owner = self.creds.api_key if self.creds is not None else None
        if owner is not None and msg.get("owner") not in (None, owner):
            return
        kind = str(msg.get("type", "")).upper()
        left = _f(msg.get("original_size")) - _f(msg.get("size_matched"))
        with self.lock:
            self.order_seen = time.time()
            if oid in self.dead:
                return
            if kind == "CANCELLATION" or left <= 1e-9 or str(msg.get("status", "")).upper() in (
                    "CANCELED", "CANCELLED", "MATCHED", "INVALID"):
                self.orders.pop(oid, None)
                return
            self.orders[oid] = {k: msg.get(k) for k in (
                "id", "market", "asset_id", "side", "price", "original_size", "size_matched", "outcome",
                "created_at", "expiration", "order_type", "status")}


def _flip(side) -> str:
    s = str(side or "").upper()
    return {"BUY": "SELL", "SELL": "BUY"}.get(s, s)
