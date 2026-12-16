"""Websocket feed: parsing Polymarket's messages, and what the bot does with them."""
import json
import time
import types

from rewards_bot import bot as bot_mod
from rewards_bot import polymarket as pm
from rewards_bot.stream import Feed

from test_live_guard import KillClient, _held_bot


def feed(creds=None):
    f = Feed(creds=creds)
    f.assets = ["Y1", "N1"]
    f.markets = ["isr"]
    return f


def test_book_then_price_changes_give_the_mid():
    f = feed()
    f.handle("market", {"event_type": "book", "asset_id": "Y1",
                        "bids": [{"price": "0.69", "size": "100"}, {"price": "0.70", "size": "50"}],
                        "asks": [{"price": "0.72", "size": "80"}]})
    assert abs(f.mid("Y1") - 0.71) < 1e-9 and f.wake.is_set()
    # best bid pulled: the level goes to size 0
    f.handle("market", {"event_type": "price_change", "market": "isr",
                        "price_changes": [{"asset_id": "Y1", "price": "0.70", "side": "BUY", "size": "0"}]})
    assert abs(f.mid("Y1") - 0.705) < 1e-9
    # Polymarket's own best bid / ask win when sent
    f.handle("market", {"event_type": "price_change", "market": "isr",
                        "price_changes": [{"asset_id": "Y1", "price": "0.60", "side": "SELL", "size": "5",
                                           "best_bid": "0.59", "best_ask": "0.60"}]})
    assert abs(f.mid("Y1") - 0.595) < 1e-9
    assert f.mid("N1") is None                      # no book yet


def test_tokens_we_do_not_watch_are_ignored():
    f = feed()
    f.handle("market", {"event_type": "book", "asset_id": "ZZ", "bids": [], "asks": []})
    assert "ZZ" not in f.books


def test_our_maker_fill_is_reported_once():
    creds = types.SimpleNamespace(api_key="me", api_secret="s", api_passphrase="p")
    f = feed(creds)
    trade = {"event_type": "trade", "status": "MATCHED", "market": "isr", "asset_id": "N1", "side": "SELL",
             "size": "20", "price": "0.30", "taker_order_id": "t1", "trader_side": "MAKER",
             "maker_orders": [{"order_id": "o1", "owner": "me", "asset_id": "N1", "matched_amount": "20",
                               "price": "0.30", "side": "BUY"},
                              {"order_id": "o2", "owner": "someone", "asset_id": "N1",
                               "matched_amount": "5", "price": "0.30", "side": "BUY"}]}
    f.handle("user", trade)
    f.handle("user", dict(trade, status="CONFIRMED"))       # the same trade again, later
    fills = f.pop_fills()
    assert [(x["order_id"], x["side"], x["size"]) for x in fills] == [("o1", "BUY", 20.0)]
    assert f.pop_fills() == []


def test_subscriptions_carry_the_key_only_in_the_user_feed():
    creds = types.SimpleNamespace(api_key="me", api_secret="s", api_passphrase="p")
    f = feed(creds)
    assert f._subscribe_msg("market") == {"assets_ids": ["Y1", "N1"], "type": "market"}
    assert f._subscribe_msg("user")["auth"]["apiKey"] == "me"


class FakeSock:
    def __init__(self, msgs):
        self.msgs = list(msgs)
        self.sent = []

    def send(self, m):
        self.sent.append(m)

    def recv(self):
        if self.msgs:
            return self.msgs.pop(0)
        time.sleep(0.05)
        return ""

    def close(self):
        pass


def test_feed_thread_connects_subscribes_and_reads():
    sock = FakeSock([json.dumps([{"event_type": "book", "asset_id": "Y1",
                                  "bids": [{"price": "0.4", "size": "10"}],
                                  "asks": [{"price": "0.42", "size": "10"}]}])])
    f = Feed(connect=lambda url: sock)
    f.watch(["Y1"], ["isr"])
    f.start()
    for _ in range(50):
        if f.mid("Y1") is not None:
            break
        time.sleep(0.02)
    f.stop()
    assert json.loads(sock.sent[0]) == {"assets_ids": ["Y1"], "type": "market"}
    assert abs(f.mid("Y1") - 0.41) < 1e-9


def _bot_with_feed(tmp_path, monkeypatch):
    client = KillClient()
    b = _held_bot(tmp_path, monkeypatch, "", client)
    b.feed = feed()
    b.cancelled = []
    monkeypatch.setattr(bot_mod.Bot, "cancel", lambda self, ids: self.cancelled.extend(ids))
    return b


def test_a_fill_on_the_feed_acts_at_once(tmp_path, monkeypatch):
    b = _bot_with_feed(tmp_path, monkeypatch)
    b.my_orders["o1"] = {"cid": "isr", "side": "BUY", "until": time.time() + 300}
    b.last_pos = {"Y1": 0.0, "N1": 0.0}
    b.feed.fills = [{"order_id": "o1", "token": "N1", "side": "BUY", "size": 20.0, "price": 0.30,
                     "maker": True, "ts": time.time() - 1}]
    assert b.feed_check() is True
    assert b.cancelled == ["o1"]                         # the unfilled rest of the order
    assert "isr" in b.buy_hold and "N1" in b.fill_time   # no new buys; hedge timer from the fill
    events = [json.loads(l) for l in (b.cfg.state_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "fill_seen" and e["token"] == "NO" for e in events)


def test_someone_elses_fill_is_ignored(tmp_path, monkeypatch):
    b = _bot_with_feed(tmp_path, monkeypatch)
    b.feed.fills = [{"order_id": "x", "token": "N1", "side": "BUY", "size": 5.0, "price": 0.3,
                     "maker": True, "ts": time.time()}]
    assert b.feed_check() is False and b.cancelled == [] and not b.buy_hold


def test_a_tick_move_requotes_and_a_jump_pulls(tmp_path, monkeypatch):
    b = _bot_with_feed(tmp_path, monkeypatch)
    b.last_step = time.time() - 5
    b.quoting.add("isr")
    b.quoted_mid["isr"] = 0.700
    b.feed.handle("market", {"event_type": "book", "asset_id": "Y1",
                             "bids": [{"price": "0.700", "size": "50"}], "asks": [{"price": "0.701", "size": "5"}]})
    assert b.feed_check() is False                      # moved less than a tick
    b.feed.handle("market", {"event_type": "book", "asset_id": "Y1",
                             "bids": [{"price": "0.702", "size": "50"}], "asks": [{"price": "0.703", "size": "5"}]})
    assert b.feed_check() is True                       # a tick or more: re-quote now
    b.feed.handle("market", {"event_type": "book", "asset_id": "Y1",
                             "bids": [{"price": "0.75", "size": "50"}], "asks": [{"price": "0.76", "size": "5"}]})
    b.feed_check()
    assert "isr" not in b.quoting and b.skip_reason["isr"] == "price jump"


def test_hedge_time_wakes_the_bot(tmp_path, monkeypatch):
    b = _bot_with_feed(tmp_path, monkeypatch)
    b.cfg.hedge_after_s = 180
    b.cfg.passive_exit_s = 0
    b.last_step = time.time() - 10
    b.fill_time["N1"] = time.time() - 100
    assert b.feed_check() is False
    b.fill_time["N1"] = time.time() - 181
    assert b.feed_check() is True


def test_hedge_timer_starts_at_the_fill(tmp_path, monkeypatch):
    from rewards_bot.strategy import Book
    b = _bot_with_feed(tmp_path, monkeypatch)
    client = b.client
    b.cfg.hedge_after_s = 180
    b.cfg.passive_exit_s = 0
    b.fill_time["N1"] = time.time() - 181               # feed saw the fill 3 min ago
    b.check_hedges({"N1": 20.0}, {"isr": Book(bids=[(0.70, 50)], asks=[(0.73, 50)])})
    assert client.sold == [("N1", None, 20.0, "SELL")]  # first time the positions feed shows it


def test_rest_check_stays_on_until_the_feed_has_every_book(tmp_path, monkeypatch):
    b = _bot_with_feed(tmp_path, monkeypatch)
    b.quoting.add("isr")
    b.feed.up["market"] = True
    b.feed.last_msg["market"] = time.time()
    assert b.feed_covers_quotes() is False
    b.feed.handle("market", {"event_type": "book", "asset_id": "Y1",
                             "bids": [{"price": "0.70", "size": "50"}], "asks": [{"price": "0.72", "size": "5"}]})
    assert b.feed_covers_quotes() is True
    b.feed.last_msg["market"] = time.time() - 60       # gone quiet: back to REST
    assert b.feed_covers_quotes() is False


def test_a_fill_is_reported_even_if_matched_never_arrives():
    creds = types.SimpleNamespace(api_key="me", api_secret="s", api_passphrase="p")
    f = feed(creds)
    trade = {"event_type": "trade", "id": "tr1", "status": "MINED", "market": "sx", "asset_id": "Y",
             "side": "SELL", "size": "20", "price": "0.10", "taker_order_id": "t9", "trader_side": "MAKER",
             "maker_orders": [{"order_id": "o7", "owner": "me", "asset_id": "Y", "matched_amount": "20",
                               "price": "0.10", "side": "BUY"}]}
    f.handle("user", trade)
    f.handle("user", dict(trade, status="CONFIRMED"))
    f.handle("user", dict(trade, id="tr2", status="FAILED"))
    assert [(x["order_id"], x["size"]) for x in f.pop_fills()] == [("o7", 20.0)]
