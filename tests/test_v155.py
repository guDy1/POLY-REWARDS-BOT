"""v1.55: faster scan (batched books, incremental trade history, feed books for candidates),
open orders from the user feed, Orders tab actions and orders placed by hand."""
import json
import types

import pytest

from rewards_bot import bot as bot_mod, polymarket as pm, scanner
from rewards_bot.stream import Feed
from test_live_guard import FakeClient, live_cfg


# ---------- scanner ----------

def test_read_books_batches_feed_first_then_singles(monkeypatch):
    feed = types.SimpleNamespace(book_raw=lambda t: {"bids": [], "asks": [], "src": "feed"} if t == "f" else None)
    calls = []

    def batch(ids):
        calls.append(list(ids))
        return {t: {"src": "batch"} for t in ids if t != "x"}       # "x" missing from the batch answer
    monkeypatch.setattr(pm, "order_books", batch)
    monkeypatch.setattr(pm, "order_book", lambda t: {"src": "single"})
    toks = ["f", "x"] + [f"t{i}" for i in range(60)]
    books, n = scanner.read_books(toks, feed)
    assert books["f"]["src"] == "feed" and books["x"]["src"] == "single" and books["t59"]["src"] == "batch"
    assert n == {"feed": 1, "batch": 60, "single": 1}
    assert sorted(len(c) for c in calls) == [11, 50]                 # 61 tokens: 2 requests, not 61


def test_trade_history_reads_only_what_is_new(monkeypatch):
    scanner._LOSS_CACHE.clear()
    T = 1_000_000
    tape = [{"token_id": "Y", "side": "SELL", "size": 10, "timestamp": T - 100 * i} for i in range(5)]
    seen = []

    def fake(cid, since, max_pages=10):
        seen.append(since)
        return [t for t in tape if t["timestamp"] >= since]
    monkeypatch.setattr(pm, "recent_trades", fake)
    first = scanner.sells_per_day("c", "Y", None, now=T)
    tape.insert(0, {"token_id": "Y", "side": "SELL", "size": 10, "timestamp": T + 5})
    second = scanner.sells_per_day("c", "Y", None, now=T + 10)
    assert seen == [T - scanner.LOSS_WINDOW_S, T]                     # 2nd read: only from the newest kept
    assert second["YES"] > first["YES"]                               # the new sell counts...
    third = scanner.sells_per_day("c", "Y", None, now=T + 20)
    assert third["YES"] == pytest.approx(second["YES"], rel=1e-3)     # ...once
    scanner.FEED = types.SimpleNamespace(quiet_since=lambda toks, ts: True)
    try:
        scanner.sells_per_day("c", "Y", None, now=T + 30, tokens=["Y", "N"])
    finally:
        scanner.FEED = None
    assert len(seen) == 3                                             # feed saw no trade: nothing read


# ---------- feed ----------

def feed(creds=None):
    f = Feed(creds=creds)
    f.up = {"market": True, "user": True}
    f.last_msg = {"market": 9e18, "user": 9e18}
    f.connected_at = {"market": 0.0, "user": 0.0}
    return f


class Sock:
    def __init__(self):
        self.sent = []

    def send(self, m):
        self.sent.append(json.loads(m))

    def close(self):
        self.closed = True


def test_candidates_are_added_with_subscribe_frames_and_never_wake_the_bot():
    f = feed()
    s = Sock()
    f.socks["market"] = s
    f.subscribed = {"Y1", "N1"}
    f.assets = ["N1", "Y1"]
    f.watch(["Y1", "N1"], [], extra=["C1", "C2"])
    assert s.sent == [{"assets_ids": ["C1", "C2"], "operation": "subscribe"}]
    assert f.socks.get("market") is s                                 # no reconnect
    f.handle("market", {"event_type": "book", "asset_id": "C1", "bids": [{"price": "0.4", "size": "10"}],
                        "asks": [{"price": "0.45", "size": "5"}]})
    assert not f.wake.is_set()
    assert f.book_raw("C1") == {"asset_id": "C1", "bids": [{"price": "0.4", "size": "10.0"}],
                                "asks": [{"price": "0.45", "size": "5.0"}]}
    f.watch(["Y1", "N1"], [], extra=["C2"])
    assert s.sent[-1] == {"assets_ids": ["C1"], "operation": "unsubscribe"} and "C1" not in f.books


def test_quiet_since_needs_a_followed_book_and_no_print():
    f = feed()
    f.assets, f.extra = ["Y1"], ["C1"]
    assert not f.quiet_since(["C1"], 0)                               # no snapshot yet
    f.handle("market", {"event_type": "book", "asset_id": "C1", "bids": [], "asks": []})
    f.books["C1"].seeded = 100.0                  # fixed times: Windows' clock ticks every ~15 ms
    assert f.quiet_since(["C1"], 101.0) and not f.quiet_since(["C1"], 99.0)
    f.handle("market", {"event_type": "last_trade_price", "asset_id": "C1", "price": "0.4", "size": "5"})
    assert f.prints["C1"] > 101.0
    assert not f.quiet_since(["C1"], 101.0)       # a trade printed since then


def test_order_events_keep_our_open_orders():
    creds = types.SimpleNamespace(api_key="me", api_secret="s", api_passphrase="p")
    f = feed(creds)
    o = {"event_type": "order", "id": "o1", "owner": "me", "market": "m", "asset_id": "Y", "side": "BUY",
         "price": "0.4", "original_size": "20", "size_matched": "0", "type": "PLACEMENT", "status": "LIVE"}
    f.handle("user", o)
    f.handle("user", dict(o, id="o2", owner="someone"))
    assert [x["id"] for x in f.open_orders("m")] == ["o1"]
    f.handle("user", dict(o, type="UPDATE", size_matched="5"))
    assert f.open_orders("m")[0]["size_matched"] == "5"
    f.handle("user", dict(o, type="UPDATE", size_matched="20"))
    assert f.open_orders("m") == []                                   # fully matched
    f.handle("user", dict(o, id="o3"))
    f.drop_order("o3")
    f.handle("user", dict(o, id="o3"))                                # a late PLACEMENT after our cancel
    assert f.open_orders("m") == []


# ---------- bot ----------

class Client(FakeClient):
    def __init__(self):
        super().__init__()
        self.cancelled_ids, self.rest_reads = [], 0
        self.orders = [{"id": "b1", "side": "BUY", "asset_id": "Y", "price": "0.40", "original_size": "20",
                        "size_matched": "0"}]

    def cancel_orders(self, ids):
        self.cancelled_ids += ids
        self.orders = [o for o in self.orders if o["id"] not in ids]
        return {"canceled": ids}

    def get_open_orders(self, params):
        self.rest_reads += 1
        return [dict(o) for o in self.orders]


def live_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = Client()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 20.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    b.infos = {"m": pm.MarketInfo("m", "mkt", "q", "Y", "N", 0.01, 5, 20, 3.5, 20.0, True, None)}
    return b, client


def test_open_orders_come_from_the_feed_between_rest_reads(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    b.feed = feed()
    assert [o["id"] for o in b.open_orders("m")] == ["b1"] and client.rest_reads == 1
    b.open_orders("m")
    assert client.rest_reads == 1                                     # the feed answered
    b.cancel(["b1"])
    assert b.open_orders("m") == [] and client.rest_reads == 2        # after a cancel: REST again
    b.orders_synced["m"] -= b.ORDERS_REST_S + 1
    b.open_orders("m")
    assert client.rest_reads == 3                                     # the 30 s safety read
    b.feed.up["user"] = False
    b.open_orders("m")
    assert client.rest_reads == 4                                     # feed down: REST every time


def test_manual_order_is_placed_and_left_alone(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    placed = []

    def post(self, info, q, ttl=None, post_only=True):
        placed.append((q.token, q.side, q.price, q.size, ttl, post_only))
        client.orders.append({"id": "h1", "side": q.side, "asset_id": "Y", "price": str(q.price),
                              "original_size": str(q.size), "size_matched": "0"})
        return "h1"
    monkeypatch.setattr(bot_mod.Bot, "post", post)
    (tmp_path / "order-1.req").write_text(json.dumps({"market": "mkt", "token": "YES", "side": "BUY",
                                                      "price": 0.33, "size": 15, "post_only": False}))
    (tmp_path / "order-2.req").write_text(json.dumps({"market": "nope", "token": "YES", "side": "BUY",
                                                      "price": 0.33, "size": 15}))
    b.order_requests()
    assert placed == [("YES", "BUY", 0.33, 15, 0, False)] and "h1" in b.manual_orders
    assert json.loads((tmp_path / "manual_orders.json").read_text())["h1"]["price"] == 0.33
    ev = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines() if "manual_order" in l]
    assert [e["ok"] for e in ev] == [True, False] and "not found" in ev[1]["error"]
    b.cancel_market(b.infos["m"], "price jump", keep_manual=True)
    assert client.cancelled_ids == ["b1"]                             # the hand-placed order stays
    (tmp_path / "cancel-1.req").write_text("h1")
    b.order_requests()
    assert client.cancelled_ids == ["b1", "h1"] and "h1" not in b.manual_orders


def test_order_rows_mark_hand_placed_orders(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    rows = bot_mod.order_rows(client.orders, {"YES": "Y", "NO": "N"}, b.infos["m"], 0.41)
    assert rows[0]["id"] == "b1" and rows[0]["dist_c"] == 1.0


# ---------- panel ----------

def test_order_request_checks_the_fields():
    cp = pytest.importorskip("control_panel")
    req, err = cp.order_request("mkt", "yes", "buy", "0.12", "50")
    assert err is None and req == {"market": "mkt", "token": "YES", "side": "BUY", "price": 0.12, "size": 50,
                                   "post_only": True}
    assert cp.order_request("mkt", "YES", "BUY", "12", "50")[1].startswith("The price is per share")
    assert cp.order_request("mkt", "YES", "BUY", "x", "50")[1] == "Price and shares must be numbers."
    assert cp.order_request(None, "YES", "BUY", "0.1", "5")[1] == "Pick a market."


def test_orders_table_marks_hand_placed_orders_and_keys_rows():
    cp = pytest.importorskip("control_panel")
    data = {"at": 1, "orders": [{"id": "h1", "market": "mkt", "token": "YES", "side": "BUY", "price": 0.3,
                                 "size": 10, "filled": 0, "manual": True},
                                {"id": "bad", "price": "x"}]}
    rows, _ = cp.orders_table(data, 2)
    recs = cp.order_recs(data)
    assert len(rows) == len(recs) == 1 and rows[0][1][0].endswith("(by hand)") and recs[0]["id"] == "h1"
    assert cp.slug_of_iid(f"{recs[0]['id']}|{recs[0]['market']}") == "mkt"
