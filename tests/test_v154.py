"""v1.54: pauses stop buys only (exit sells of held shares stay), one skip event per pause, the
Open positions card prices at the wallet's price now, Orders tab."""
import json
import time

import pytest

from rewards_bot import bot as bot_mod, config as config_mod, polymarket as pm
from test_live_guard import FakeClient, live_cfg


class Client(FakeClient):
    def __init__(self):
        super().__init__()
        self.cancelled_ids = []

    def cancel_orders(self, ids):
        self.cancelled_ids += ids
        return {"canceled": ids}


def pumped_bot(tmp_path, monkeypatch, held):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    client = Client()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 20.0)
    orders = [{"id": "b1", "side": "BUY", "asset_id": "N", "price": "0.88", "original_size": "20", "size_matched": "0"},
              {"id": "s1", "side": "SELL", "asset_id": "Y", "price": "0.11", "original_size": "60", "size_matched": "0"}]
    monkeypatch.setattr(bot_mod.Bot, "open_orders", lambda self, cid: [o for o in orders if o["id"] not in client.cancelled_ids])
    monkeypatch.setattr(bot_mod.Bot, "refresh_infos", lambda self: None)
    monkeypatch.setattr(bot_mod.Bot, "positions", lambda self: {"Y": held} if held else {})
    monkeypatch.setattr(bot_mod.Bot, "swing_why", lambda self, cid, info, mid, now: "YES pumped 219% over its 1h low (max 25%)")
    posted = []
    monkeypatch.setattr(bot_mod.Bot, "post", lambda self, info, q: posted.append((q.side, q.token, q.price, q.size)) or "x")
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.10", "size": "500"}],
                                                     "asks": [{"price": "0.11", "size": "500"}]})
    b = bot_mod.Bot(live_cfg(tmp_path))
    b.infos = {"r": pm.MarketInfo("r", "rsa-1024", "q", "Y", "N", 0.01, 5, 20, 3.5, 20.0, True, None)}
    b.entry["Y"] = 0.10
    return b, client, posted


def test_pump_pause_keeps_the_exit_sell_of_held_shares(tmp_path, monkeypatch):
    b, client, posted = pumped_bot(tmp_path, monkeypatch, 60.0)
    b.step()
    assert client.cancelled_ids == ["b1"]                       # the buy goes, the sell stays
    assert all(side == "SELL" for side, *_ in posted)
    b.step()
    b.step()
    skips = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines() if '"skip"' in l]
    assert len(skips) == 1 and "sell-only" in skips[0]["note"] and skips[0]["mid"] == 0.105


def test_pump_pause_without_shares_cancels_everything(tmp_path, monkeypatch):
    b, client, posted = pumped_bot(tmp_path, monkeypatch, 0.0)
    b.step()
    assert sorted(client.cancelled_ids) == ["b1", "s1"] and posted == []


def test_skip_key_groups_a_pause():
    assert bot_mod.skip_key("YES pumped 219% over its 1h low (max 25%)") == bot_mod.skip_key("YES pumped 217% over it")
    assert bot_mod.skip_key("swing 22c in 1h (max 20c)") == "swing"
    assert bot_mod.skip_key("price jump, paused until 19:20Z") == "price jump"


def test_open_card_uses_the_wallet_prices():
    cp = pytest.importorskip("control_panel")
    quotes = (5.57, -5.05, 2, 0)                                  # RSA at a stale 0.035 mid
    hist = {"error": "", "open": [{"value": 6.75, "pnl": 0.75}, {"value": 3.47, "pnl": -1.15}]}
    assert cp.open_card(quotes, hist, True) == (pytest.approx(10.22), pytest.approx(-0.40), 2, 0)
    assert cp.open_card(quotes, None, True) == quotes            # not loaded yet
    part = {"error": "", "open": [{"value": 6.75, "pnl": 0.75}, {"value": 3.47, "pnl": None}]}
    assert cp.open_card(quotes, part, True) == quotes            # running, a price missing: quotes
    assert cp.open_card(quotes, part, False)[2:] == (2, 1)       # stopped: the wallet, as before


def test_open_orders_file_lists_what_polymarket_holds(tmp_path, monkeypatch):
    b, client, posted = pumped_bot(tmp_path, monkeypatch, 60.0)
    b.step()
    data = json.loads((tmp_path / "open_orders.json").read_text())
    assert [o["id"] for o in data["orders"]] == ["s1"]          # the buy was cancelled, the exit sell stays
    o = data["orders"][0]
    assert o["market"] == "rsa-1024" and o["token"] == "YES" and o["side"] == "SELL"
    assert o["price"] == 0.11 and o["size"] == 60 and o["dist_c"] == 0.5 and o["in_band"] is True


def test_order_rows_measure_no_orders_on_the_yes_scale():
    info = pm.MarketInfo("r", "m", "q", "Y", "N", 0.01, 5, 20, 3.5, 20.0, True, None)
    rows = bot_mod.order_rows([{"side": "BUY", "asset_id": "N", "price": "0.85", "original_size": "20"}],
                              {"YES": "Y", "NO": "N"}, info, 0.10)
    assert rows[0]["token"] == "NO" and rows[0]["dist_c"] == 5.0 and rows[0]["in_band"] is False


def test_orders_table_totals_and_columns():
    cp = pytest.importorskip("control_panel")
    now = 1_000_000.0
    data = {"at": now - 5, "orders": [
        {"market": "rsa-1024", "token": "YES", "side": "SELL", "price": 0.11, "size": 60, "filled": 0,
         "mid": 0.105, "dist_c": 0.5, "in_band": True, "created": now - 90, "expires": 0},
        {"market": "x", "token": "NO", "side": "BUY", "price": 0.5, "size": 20, "filled": 5,
         "mid": 0.5, "dist_c": 0, "in_band": True, "created": now - 30, "expires": now + 3600}]}
    rows, head = cp.orders_table(data, now)
    assert "2 open orders" in head and "$7.50 in buys" in head and "$6.60 in sells" in head
    assert rows[0][0] == "SELL" and rows[0][1][8] == "-" and rows[0][1][9] == "1m 30s"
    assert rows[1][1][4] == "15  (5 of 20 filled)" and rows[1][1][8] == "yes" and rows[1][1][10] == "1h 0m"
    assert "may be stopped" in cp.orders_table(data, now + 600)[1]
    assert cp.orders_table({}, now)[0] == []
