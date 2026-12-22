"""v1.65: no false stop-loss while a filled buy isn't in the positions feed yet, no re-sent market sells that
can't fill, and watch mode (simulated quoting on public data)."""
import json
import time
import types

import pytest

from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm
from rewards_bot import watch
from rewards_bot.strategy import Book, Quote

INFO = dict(condition_id="c1", slug="moon", question="q", yes_token="Y", no_token="N", tick=0.01, min_order=5.0,
            min_size=20.0, max_spread=4.5, daily_rate=50.0, accepting_orders=True, end_date_iso=None)


def events(b, kind=None):
    path = b.cfg.state_dir / "events.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return [r for r in rows if kind is None or r["event"] == kind]


def make(tmp_path, **kw):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, state_dir=tmp_path / "state", **kw))
    b.infos = {"c1": pm.MarketInfo(**INFO)}
    return b


# ---- the stop-loss ----
DEC18 = dict(cash=8.5320, start=29.1827, payout=2.1107, limit=20.43, size=27.0, price=0.29)


def dec18_drawdown(b, pos):
    eq = DEC18["cash"] + b.pending_value(pos)
    return eq - DEC18["start"] - DEC18["payout"], eq


def test_dec18_false_stop(tmp_path):
    b = make(tmp_path, max_loss=DEC18["limit"])
    dd, _ = dec18_drawdown(b, {})
    assert dd <= -DEC18["limit"]                                    # what stopped the bot
    b.note_pending_buy("Y", DEC18["size"], DEC18["price"], time.time(), {})
    dd, eq = dec18_drawdown(b, {})
    assert dd == pytest.approx(-14.93, abs=0.01)
    assert not b.stop_loss_waits(dd, eq) and not b.stop_loss_check(dd, eq, {"Y": 1.0})
    assert not b.state.stopped


def test_pending_buy_ends_when_the_shares_show_or_after_3_min(tmp_path):
    b = make(tmp_path)
    b.note_pending_buy("Y", 10, 0.30, 1000.0, {"Y": 5.0})
    b.note_pending_buy("Y", 10, 0.20, 1000.0, {"Y": 5.0})           # a second part of the same fill
    assert b.pending_value({"Y": 5.0}, 1001.0) == pytest.approx(5.0)
    assert b.pending_value({"Y": 15.0}, 1002.0) == pytest.approx(2.5)
    assert b.pending_value({"Y": 25.0}, 1003.0) == 0 and not b.pending_buys
    b.note_pending_buy("Y", 10, 0.30, 1000.0, {})
    assert b.pending_value({}, 1000.0 + b.PENDING_BUY_S + 1) == 0


def test_stop_needs_the_limit_passed_for_15_s(tmp_path):
    b = make(tmp_path, max_loss=10.0)
    assert b.stop_loss_waits(-11, 20, now=100.0) and b.stop_loss_waits(-11, 20, now=110.0)
    assert not b.stop_loss_waits(-5, 26, now=112.0) and b.stop_since is None        # back over it: starts afresh
    assert b.stop_loss_waits(-11, 20, now=120.0)
    assert not b.stop_loss_waits(-11, 20, now=136.0)                                # a real loss still stops
    b.stop_loss_check(-11, 20, {"Y": 1.0})
    assert b.state.stopped and len(events(b, "stop_loss_confirming")) == 2


def test_no_wait_when_started_again_after_a_stop(tmp_path):
    b = make(tmp_path, max_loss=10.0)
    b.state.data.update(stopped=False, stop_restart=True)
    assert not b.stop_loss_waits(-15, 15, now=100.0)
    b.stop_loss_check(-15, 15, {})
    assert b.state.data["stop_floor"] == -15 and not b.state.stopped


# ---- the hedge ----
def test_hedge_waits_for_a_bid_it_may_sell_to(tmp_path):
    b = make(tmp_path, hedge_after_s=3600.0, passive_exit_s=0.0)
    sold, pulled = [], []
    b.client = types.SimpleNamespace()
    b.kill_sell = lambda r, protocols, event="", floor=None: sold.append((r["size"], floor)) or True
    b.cancel_market = lambda info, why, **kw: pulled.append(why)
    b.entry = {"Y": 0.17}
    b.held_since = {"Y": time.time() - 7 * 3600}                    # past the big-drop hold too
    thin = Book(bids=[(0.001, 5000.0)], asks=[(0.02, 100.0)])
    for _ in range(3):
        b.check_hedges({"Y": 60.0}, {"c1": thin})
    assert not sold and not pulled and len(events(b, "hedge_waiting")) == 1 and not events(b, "hedge")
    b.check_hedges({"Y": 60.0}, {"c1": Book(bids=[(0.02, 100.0)], asks=[(0.03, 100.0)])})
    assert sold == [(60.0, 0.01)] and pulled and "Y" not in b.hedge_wait


# ---- watch mode ----
def watcher(tmp_path, monkeypatch, trades=None, **kw):
    def no_client(cfg):
        raise AssertionError("watch mode made a trading client")
    monkeypatch.setattr(pm, "make_client", no_client)
    monkeypatch.setattr(pm, "recent_trades", lambda cid, since, max_pages=10: list(trades or []))
    base = config_mod.Config(dry_run=True, bankroll=30.0, reserve=1.0, state_dir=tmp_path / "x", **kw)
    b = watch.WatchBot(watch.variant_config(base, tmp_path / "watch", "today", {}))
    b.infos = {"c1": pm.MarketInfo(**INFO)}
    return b


def trade(token, side, price, size, ts, tx="t1"):
    return {"token_id": token, "side": side, "price": price, "size": size, "timestamp": ts, "transaction_hash": tx}


def rest(b, name, side, price, size, age=30):
    oid = b.post(b.infos["c1"], Quote(name, side, price, size))
    b.sim_orders[oid]["posted"] -= age
    return oid


def test_watch_config_is_never_live_and_has_no_keys(tmp_path):
    live = config_mod.Config(dry_run=False, private_key="0xabc", funder="0xf", api_key="k", api_secret="s",
                             api_passphrase="p", min_day_roi=1.5, min_age_h=12.0)
    c = watch.variant_config(live, tmp_path, "strict", watch.STRICT)
    assert c.dry_run and not c.stream
    assert (c.private_key, c.funder, c.api_key, c.api_secret, c.api_passphrase) == ("",) * 5
    assert c.min_age_h == 72 and c.min_day_roi == 1.5               # never looser than the rules set now
    with pytest.raises(ValueError):
        watch.WatchBot(live)


def test_watch_main_blanks_the_wallet_keys(tmp_path, monkeypatch):
    (tmp_path / "markets.json").write_text('{"markets": []}')
    (tmp_path / ".env").write_text("PRIVATE_KEY=0xsecret\nFUNDER_ADDRESS=0xf\nCLOB_API_KEY=k\nDRY_RUN=false\n")
    monkeypatch.chdir(tmp_path)
    for k in ("PRIVATE_KEY", "FUNDER_ADDRESS", "CLOB_API_KEY", "CLOB_SECRET", "CLOB_PASSPHRASE", "DRY_RUN", "MODE",
              "STOP_LOSS", "BANKROLL", "RESERVE", "MAX_MARKET_USD", "MAX_MARKETS"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("MAX_MARKETS", "2")
    monkeypatch.setenv("WATCH_BANKROLL", "30")
    monkeypatch.setenv("WATCH_DIR", str(tmp_path / "watch"))
    got = {}
    monkeypatch.setattr(watch, "run", lambda folder, base: got.update(folder=folder, base=base))
    watch.main()
    c = got["base"]
    assert c.dry_run and c.private_key == "" and c.funder == "" and c.api_key == ""
    assert c.bankroll == 30 and c.max_markets == 2 and c.max_market_usd == pytest.approx(14.4)


@pytest.mark.parametrize("name,t,hit", [
    ("YES", ("Y", "SELL", 0.30, 50), True), ("YES", ("Y", "SELL", 0.29, 50), True),
    ("YES", ("Y", "SELL", 0.31, 50), False), ("YES", ("Y", "BUY", 0.30, 50), False),
    ("YES", ("N", "BUY", 0.70, 50), True), ("YES", ("N", "BUY", 0.69, 50), False),
    ("NO", ("N", "SELL", 0.30, 50), True), ("NO", ("Y", "BUY", 0.70, 50), True),
    ("NO", ("Y", "SELL", 0.30, 50), False)])
def test_watch_buy_fills_only_on_trades_that_reach_it(tmp_path, monkeypatch, name, t, hit):
    b = watcher(tmp_path, monkeypatch, [trade(*t, time.time() - 5)])
    rest(b, name, "BUY", 0.30, 20)
    b.match_trades()
    token = "Y" if name == "YES" else "N"
    assert (b.positions().get(token) == 20) is hit
    assert b.cash() == pytest.approx(30 - 6 if hit else 30)
    assert not hit or not b.open_orders("c1")


def test_watch_ignores_trades_outside_the_orders_life_and_counts_each_once(tmp_path, monkeypatch):
    now = time.time()
    trades = [trade("Y", "SELL", 0.30, 50, now - 60, "old")]
    b = watcher(tmp_path, monkeypatch, trades)
    rest(b, "YES", "BUY", 0.30, 20)
    b.match_trades()
    assert not b.sim_pos                                            # traded before the order was up
    trades.append(trade("Y", "SELL", 0.30, 8, now - 5, "new"))
    b.last_trades.clear()
    b.match_trades()
    assert b.sim_pos["Y"]["size"] == 8 and not b.open_orders("c1")  # a small trade fills only its size
    rest(b, "YES", "SELL", 0.31, 8)
    b.last_trades.clear()
    b.match_trades()                                                # the same trades again: nothing new
    assert b.sim_pos["Y"]["size"] == 8 and b.totals["buys"] == 1


def test_watch_exit_sell_books_the_profit(tmp_path, monkeypatch):
    now = time.time()
    b = watcher(tmp_path, monkeypatch, [trade("Y", "SELL", 0.30, 50, now - 20, "a"),
                                        trade("Y", "BUY", 0.33, 12, now - 10, "b")])
    rest(b, "YES", "BUY", 0.30, 20)
    b.match_trades()
    rest(b, "YES", "SELL", 0.32, 20)
    b.seen_trades.clear()
    b.last_trades.clear()
    b.match_trades()
    assert b.sim_pos["Y"]["size"] == pytest.approx(8)
    assert b.totals["closed_pnl"] == pytest.approx(0.24)
    assert float(b.open_orders("c1")[0]["size_matched"]) == pytest.approx(12)


def test_watch_market_sell_walks_the_real_book(tmp_path, monkeypatch):
    b = watcher(tmp_path, monkeypatch)
    b.sim_pos["N"] = {"size": 30.0, "avg": 0.40, "cid": "c1", "slug": "moon", "name": "NO", "mark": 0.4}
    b.raw_books["c1"] = Book(bids=[(0.60, 10)], asks=[(0.65, 10.0), (0.67, 10.0), (0.80, 100.0)])
    row = {"token_id": "N", "condition_id": "c1", "slug": "moon", "outcome": "NO", "size": 30, "price": 0.35}
    assert b.kill_sell(row, {}, event="hedge_sell", floor=0.33)
    assert b.sim_pos["N"]["size"] == pytest.approx(10)              # 0.20 is under the floor
    assert b.totals["closed_pnl"] == pytest.approx(10 * -0.05 + 10 * -0.07)
    assert not b.kill_sell(row, {}, floor=0.50)


def test_watch_book_has_our_orders_in_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.30", "size": "100"}],
                                                     "asks": [{"price": "0.33", "size": "50"}]})
    b = watcher(tmp_path, monkeypatch)
    rest(b, "YES", "BUY", 0.30, 20)
    rest(b, "NO", "BUY", 0.68, 20)
    book = b.read_book(b.infos["c1"])
    assert book.bids == [(0.30, 120.0)] and book.asks == [(0.32, 20.0), (0.33, 50.0)]
    assert b.raw_books["c1"].asks == [(0.33, 50.0)]


def test_watch_full_cycle_quotes_fills_and_survives_a_restart(tmp_path, monkeypatch):
    trades = []
    monkeypatch.setattr(pm, "market_info", lambda cid: pm.MarketInfo(**INFO))
    monkeypatch.setattr(pm, "order_book", lambda t: {
        "bids": [{"price": "0.30", "size": "100"}, {"price": "0.29", "size": "100"}, {"price": "0.28", "size": "100"}],
        "asks": [{"price": "0.32", "size": "100"}, {"price": "0.33", "size": "100"}]})
    monkeypatch.setattr(watch.WatchBot, "start_scan", lambda self: None)
    b = watcher(tmp_path, monkeypatch, trades, max_market_usd=14.0, max_swing_1h=0.0, pump_pct=0.0)
    b.picks, b.last_info = ["c1"], time.time()
    b.cycle()
    assert b.last_error == ""
    mine = [o for o in b.sim_orders.values() if o["side"] == "BUY"]
    assert mine and not events(b, "quote")
    b.last_tick -= 30
    b.cycle()
    assert b.totals["quoted_secs"] >= 30 and b.totals["rewards"] > 0
    for o in b.sim_orders.values():
        o["posted"] -= 30
    name = "YES" if mine[0]["token"] == "Y" else "NO"
    trades.append(trade(mine[0]["token"], "SELL", mine[0]["price"], 500, time.time() - 1))
    b.last_trades.clear()
    b.cycle()
    assert b.totals["buys"] == 1 and b.last_error == ""
    held = b.sim_pos[mine[0]["token"]]
    assert held["name"] == name
    assert any(o["side"] == "SELL" and o["price"] >= held["avg"] + 0.01 - 1e-9 for o in b.sim_orders.values())
    s = b.summary()
    assert s["net"] == pytest.approx(s["rewards"] + s["closed_pnl"] + s["held_pnl"], abs=0.011)
    again = watch.WatchBot(b.cfg)
    assert again.sim_pos == b.sim_pos and again.totals == b.totals and again.client is None


def test_watch_closed_market_is_settled_at_its_last_price(tmp_path, monkeypatch):
    b = watcher(tmp_path, monkeypatch)
    b.infos["c1"].accepting_orders = False
    b.sim_pos["Y"] = {"size": 10.0, "avg": 0.40, "cid": "c1", "slug": "moon", "name": "YES", "mark": 0.95}
    b.mark_positions(1000.0)
    assert "Y" in b.sim_pos
    b.mark_positions(1000.0 + watch.SETTLE_AFTER_S)
    assert not b.sim_pos and b.totals["closed_pnl"] == pytest.approx(5.5)


# ---- the panel ----
def test_panel_watch_process(tmp_path):
    cp = pytest.importorskip("control_panel")
    assert not cp.is_bot_cmdline("python -u -m rewards_bot.watch")
    assert not cp.is_bot_cmdline("PolyRewardsBot.exe --run-watch")
    env = cp.watch_env(cp.PROFILES[0], 30.0, {"PRIVATE_KEY": "0xsecret", "DRY_RUN": "false", "RUN_FOR_S": "60"})
    assert env["PRIVATE_KEY"] == "" and env["DRY_RUN"] == "true" and env["WATCH_BANKROLL"] == "30"
    assert "RUN_FOR_S" not in env
    rows = dict((r[0], r[1:]) for r in cp.watch_rows([{"net": -1.5, "net_per_h": -0.012, "quoting": ["a"]}, {}]))
    assert rows["Net"][1] == "-" and rows["Net per market-hour"] == ("-$0.012", "after 1 h")
    assert rows["In markets now"] == ("1", "0")


def test_updater_leaves_the_watch_folder_alone():
    import updater
    assert "watch/" in updater.PROTECTED_DIRS
