"""v1.59: how each fill ended, market sells while our bid rested, order scoring."""
import csv
import json
import time

from rewards_bot import polymarket as pm
from rewards_bot.datalog import DataLog
from test_v155 import feed, live_bot

INFO = pm.MarketInfo("c1", "mkt", "q", "Y", "N", 0.01, 5, 20, 3.5, 20.0, True, None)


def rows(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_fill_outcomes_first_in_first_out_and_kept_across_restarts(tmp_path):
    d = DataLog(tmp_path)
    t = 1_800_000_000.0
    a = d.fill(INFO, "YES", "BUY", 10, 0.40, 10, now=t)
    b = d.fill(INFO, "YES", "BUY", 10, 0.42, 20, now=t + 60)
    d = DataLog(tmp_path)                                    # restart: open lots come back
    d.fill(INFO, "YES", "SELL", 15, 0.38, 5, now=t + 600, how="hedge")
    out = rows(tmp_path / "fill_outcomes.csv")
    assert [(r["fill_id"], r["shares"], r["ended"], r["pnl"]) for r in out] == [
        (a, "10.0", "hedge", "-0.2"), (b, "5.0", "hedge", "-0.2")]
    assert out[0]["minutes_held"] == "10.0"
    assert json.loads((tmp_path / "open_lots.json").read_text())["c1|YES"][0][2] == 5.0


def test_sells_and_scoring_in_markets_daily(tmp_path):
    d = DataLog(tmp_path)
    t = 1_800_000_000.0
    d.sells_seen("mkt", 3, 1, now=t)
    d.scoring([("mkt", "o1", "BUY", "YES", 0.4, 20, True), ("mkt", "o2", "BUY", "NO", 0.5, 20, False)], 60, now=t)
    d.scoring([("mkt", "o1", "BUY", "YES", 0.4, 20, True), ("mkt", "o2", "BUY", "NO", 0.5, 20, True)], 60, now=t + 60)
    d.flush(t + 60)
    day = time.strftime("%Y-%m-%d", time.gmtime(t))
    r = rows(tmp_path / "markets_daily" / f"{day}.csv")[0]
    assert (r["mkt_sells_while_bid"], r["mkt_opp_buys_while_bid"]) == ("3", "1")
    assert (r["order_secs_resting"], r["order_secs_scoring"]) == ("240", "180")
    log = rows(tmp_path / "orders_scoring.csv")
    assert [(x["order_id"], x["scoring"]) for x in log] == [("o1", "1"), ("o2", "0"), ("o2", "1")]   # changes only


def test_bot_counts_market_sells_on_tokens_it_bids(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.feed = feed()
    b.feed.assets = ["Y", "N"]
    b.bid_tokens = {"m": {"Y"}}
    seen = []
    monkeypatch.setattr(b.data, "sells_seen", lambda slug, s, o: seen.append((slug, s, o)))
    b.count_market_sells()                                   # first look: baseline
    for side, tok, size in (("SELL", "Y", 10), ("SELL", "Y", 2), ("BUY", "N", 6), ("SELL", "N", 9)):
        b.feed.handle("market", {"event_type": "last_trade_price", "asset_id": tok, "side": side,
                                 "size": str(size), "price": "0.4"})
    b.count_market_sells()
    assert seen == [("mkt", 1, 1)]                           # under 5 shares and the NO sell don't count


def test_bot_asks_which_orders_score(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    client.are_orders_scoring = lambda p: {"o1": True}
    got = []
    monkeypatch.setattr(b.data, "scoring", lambda rows, secs, now: got.extend(rows))
    b.own_orders = [{"id": "o1", "market": "mkt", "side": "BUY", "token": "YES", "price": 0.4, "size": 20},
                    {"id": "o2", "market": "mkt", "side": "BUY", "token": "NO", "price": 0.5, "size": 20}]
    b.check_scoring(time.time())
    assert [(r[1], r[6]) for r in got] == [("o1", True), ("o2", False)]


def test_sale_kind():
    from rewards_bot import bot as bot_mod
    b = object.__new__(bot_mod.Bot)
    b.sell_kind = {"Y": (time.time(), "hedge_sell")}
    assert b.sale_kind("Y", "SELL") == "hedge" and b.sale_kind("N", "SELL") == "exit sell" and b.sale_kind("Y", "BUY") == ""


def test_session_summary_reads_only_what_was_added(tmp_path):
    import control_panel as cp
    d = tmp_path / "state"
    d.mkdir()
    (d / "equity.csv").write_text("ts,cash,equity,pnl\n2026-12-10T00:00:00Z,10,10,0\n2026-12-10T00:01:00Z,10,11,1\n")
    (d / "events.jsonl").write_text('{"ts": "2026-12-10T00:00:30Z", "event": "fill", "side": "BUY"}\n')
    a = cp.session_summary(str(d))
    assert a["fills"] == 1 and a["pnl"] == 1
    a["transfers"].append("x")                               # callers' changes don't reach the cache
    with open(d / "events.jsonl", "a") as f:
        f.write('{"ts": "2026-12-10T00:00:40Z", "event": "fill", "side": "SELL"}\n')
    with open(d / "equity.csv", "a") as f:
        f.write("2026-12-10T00:02:00Z,10,12,2\n")
    b = cp.session_summary(str(d))
    assert b["fills"] == 2 and b["buys"] == 1 and b["pnl"] == 2 and b["transfers"] == []


def test_archived_sessions_are_cached_on_disk(tmp_path):
    import control_panel as cp
    d = tmp_path / "state_archive" / "s1"
    d.mkdir(parents=True)
    (d / "equity.csv").write_text("ts,cash,equity,pnl\n2026-12-10T00:00:00Z,10,10,0\n2026-12-10T00:01:00Z,10,9,-1\n")
    (d / "events.jsonl").write_text("")
    cp.session_summary(str(d))
    assert (tmp_path / "state_archive" / "summary_cache.pkl").exists()
    cp._SUMMARY_CACHE.clear()
    assert cp.session_summary(str(d))["pnl"] == -1


def test_wallet_check_is_remembered(tmp_path, monkeypatch):
    from rewards_bot import wallet
    b, _ = live_bot(tmp_path, monkeypatch)
    b.cfg.private_key = "0x" + "11" * 32
    b.cfg.funder = "0xABC"
    monkeypatch.setattr(wallet, "last_typed", {"x": 1}, raising=False)
    calls = []
    monkeypatch.setattr(wallet, "diagnose", lambda *a: calls.append(1) or {"verdict": "ok"})
    order = type("O", (), {"signature": "0x"})()
    assert b.check_wallet_signature(order) is False and calls == [1]
    assert b.check_wallet_signature(order) is False and calls == [1]       # second start: no check
