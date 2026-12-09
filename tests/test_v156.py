"""v1.56: unpicked markets keep the exit sell of held shares, a new pick is held PICK_HOLD_MIN,
the scanner leaves our own orders out of the book, open orders re-read after the user feed reconnects."""
import json

import pytest

from rewards_bot import bot as bot_mod, config as config_mod, polymarket as pm, scanner
from test_scanner import market
from test_v152 import cfg, setup
from test_v155 import feed, live_bot


def test_a_held_new_pick_stays_even_when_beaten(monkeypatch):
    a = market(condition_id="a", market_slug="a", rewards_min_size=10, rewards_config=[{"rate_per_day": 100}])
    b = market(condition_id="b", market_slug="b", rewards_min_size=10, rewards_config=[{"rate_per_day": 200}])
    setup(monkeypatch, [a, b], {"a": 100.0, "b": 200.0})
    assert scanner.scan(cfg(), quoting={"a"})["picks"] == ["b"]                 # 2x better: replaced...
    assert scanner.scan(cfg(), quoting={"a"}, hold={"a"})["picks"] == ["a"]     # ...unless picked < 10 min ago
    monkeypatch.setattr(scanner, "thin", lambda r, c: "too thin" if r["condition_id"] == "a" else None)
    assert scanner.scan(cfg(), quoting={"a"}, hold={"a"})["picks"] == ["b"]     # a held pick failing a filter goes


def test_the_bot_holds_new_picks_for_pick_hold_min(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=True, state_dir=tmp_path))
    seen = {}
    monkeypatch.setattr(scanner, "scan", lambda *a, **k: seen.update(k) or {"picks": ["x"]})
    monkeypatch.setattr(scanner, "save", lambda d, r: None)
    b.apply_scan({"picks": ["x"]})
    b.scan_now()
    assert seen["hold"] == {"x"}
    b.picked_at["x"] -= b.cfg.pick_hold_min * 60 + 1
    b.scan_now()
    assert seen["hold"] == set() and config_mod.Config().pick_hold_min == 10


def test_without_ours_takes_our_orders_off_both_sides():
    raw = {"bids": [{"price": "0.40", "size": "100"}, {"price": "0.39", "size": "30"}],
           "asks": [{"price": "0.45", "size": "50"}, {"price": "0.42", "size": "20"}]}
    own = [{"token": "YES", "side": "BUY", "price": 0.40, "size": 100, "filled": 0},     # all of 0.40 is ours
           {"token": "NO", "side": "BUY", "price": 0.55, "size": 30, "filled": 10},      # a YES ask at 0.45
           {"token": "YES", "side": "SELL", "price": 0.42, "size": 5, "filled": 0}]
    out = scanner.without_ours(raw, own)
    assert out["bids"] == [{"price": "0.39", "size": "30.0"}]
    assert sorted((a["price"], a["size"]) for a in out["asks"]) == [("0.42", "15.0"), ("0.45", "30.0")]
    assert scanner.without_ours(raw, None) is raw


def test_unpicked_market_with_shares_keeps_its_exit_sell(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    client.orders.append({"id": "s1", "side": "SELL", "asset_id": "Y", "price": "0.15",
                          "original_size": "60", "size_matched": "0"})
    old = b.infos["m"]
    b.picks = []
    b.cfg.auto_markets = False                                  # no scan: nothing picked
    monkeypatch.setattr(bot_mod.Bot, "positions", lambda self: {"Y": 60.0})
    monkeypatch.setattr(pm, "wallet_positions", lambda f: [])
    b.last_info = 0
    b.refresh_infos()
    assert client.cancelled_ids == ["b1"] and "m" in b.infos and b.infos["m"] is old


def test_open_orders_are_read_again_after_the_user_feed_reconnects(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    b.feed = feed()
    b.open_orders("m")
    b.open_orders("m")
    assert client.rest_reads == 1
    b.feed.connected_at["user"] = b.orders_synced["m"] + 1       # reconnected after that read
    b.open_orders("m")
    assert client.rest_reads == 2
