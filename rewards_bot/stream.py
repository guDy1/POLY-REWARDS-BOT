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

    def snapshot(self, msg: dict):
        self.bids = {_f(l.get("price")): _f(l.get("size")) for l in msg.get("bids") or msg.get("buys") or []}
        self.asks = {_f(l.get("price")): _f(l.get("size")) for l in msg.get("asks") or msg.get("sells") or []}
        self.best_bid = self.best_ask = None
        self.updated = time.time()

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


class Feed:
    """Both feeds, plus what the bot asks of them: mids, and fills since it last looked."""

    def __init__(self, log=None, creds=None, connect=None):
        self.log = log
        self.creds = creds                   # ApiCreds for the user feed (live only); never logged
        self._connect = connect              # test hook: replaces websocket.create_connection
        self.lock = threading.Lock()
        self.books: dict[str, BookState] = {}
        self.assets: list[str] = []
        self.markets: list[str] = []
        self.fills: list[dict] = []
        self.last_msg = {"market": 0.0, "user": 0.0}
        self.up = {"market": False, "user": False}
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

    def pop_fills(self) -> list[dict]:
        with self.lock:
            out, self.fills = self.fills, []
        return out

    # ----- subscriptions -----
    def watch(self, assets: list[str], markets: list[str]):
        """Set the tokens (market feed) and condition ids (user feed) to follow. A change
        reconnects the feeds with the new list."""
        assets, markets = sorted(set(assets)), sorted(set(markets))
        if assets == self.assets and markets == self.markets:
            return
        with self.lock:
            self.assets, self.markets = assets, markets
            for t in list(self.books):
                if t not in assets:
                    self.books.pop(t)
        for kind in list(self.socks):            # the loops reconnect quietly with the new lists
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
        for s in list(self.socks.values()):
            try:
                s.close()
            except Exception:
                pass

    # ----- the socket loops -----
    def _subscribe_msg(self, kind: str) -> dict | None:
        if kind == "market":
            return {"assets_ids": self.assets, "type": "market"} if self.assets else None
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
        with self.lock:
            if et == "book":
                tok = str(msg.get("asset_id", ""))
                if tok in self.assets:
                    self.books.setdefault(tok, BookState()).snapshot(msg)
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
                    self.wake.set()
            elif et == "best_bid_ask":
                b = self.books.get(str(msg.get("asset_id", "")))
                if b is not None:
                    b.best_bid = _f(msg.get("best_bid"), None)
                    b.best_ask = _f(msg.get("best_ask"), None)
                    b.updated = time.time()
                    self.wake.set()

    def _user(self, et: str, msg: dict):
        """A trade of ours. We quote as a maker, so our side is in maker_orders; a trade where we
        were the taker (a market sell) is reported with our order as the taker order."""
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
                              "market": msg.get("market"), "maker": True})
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


def _flip(side) -> str:
    s = str(side or "").upper()
    return {"BUY": "SELL", "SELL": "BUY"}.get(s, s)
