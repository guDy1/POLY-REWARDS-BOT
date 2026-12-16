"""v1.42: swing pause, market age, deposits kept out of P&L, whole balance re-read while running,
Fills tab actions (close position / don't hedge), Markets totals."""
import json
import time

import control_panel as cp
from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import history
from rewards_bot import polymarket as pm
from rewards_bot import scanner
from rewards_bot.strategy import Book


def events(tmp_path, kind):
    path = tmp_path / "events.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines() if f'"event": "{kind}"' in x] \
        if path.exists() else []


def test_swing_is_the_range_of_the_last_hour():
    now = 10_000
    pts = [(now - 5000, 0.10), (now - 3000, 0.44), (now - 1000, 0.90), (now - 10, 0.86)]
    assert pm.swing(pts, now) == 0.46                     # the 0.10 point is over an hour old
    assert pm.swing([(now, 0.5)], now) == 0.0


def test_scanner_skips_a_market_that_swung_more_than_the_limit(monkeypatch):
    cfg = config_mod.Config(max_swing_1h=0.20)
    monkeypatch.setattr(pm, "price_history", lambda tok, start, end=None: [(time.time() - 60, 0.44),
                                                                           (time.time(), 0.90)])
    r = {}
    assert scanner.swing_check(r, cfg, "tok") == "swing 46c in 1h (max 20c)"
    assert r["swing"] == 0.46
    monkeypatch.setattr(pm, "price_history", lambda tok, start, end=None: [(time.time() - 60, 0.50),
                                                                           (time.time(), 0.60)])
    assert scanner.swing_check({}, cfg, "tok") is None
    assert scanner.swing_check({}, config_mod.Config(max_swing_1h=0), "tok") is None   # off


def test_market_age_from_created_at():
    now = 1796353389                                      # 2026-12-04 03:03 UTC
    assert scanner.age_hours({"created_at": "2026-12-03T17:56:00Z"}, now) == 9.1
    assert scanner.age_hours({}, now) is None
    assert cp.age_text(9.1) == "9h" and cp.age_text(72) == "3d" and cp.age_text(None) == "-"


def test_bot_pauses_a_swinging_market(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    info = pm.MarketInfo("c1", "congress", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    now = time.time()
    monkeypatch.setattr(pm, "price_history", lambda tok, start, end=None: [(now - 1800, 0.44)])
    assert b.swing_why("c1", info, 0.90, now) == "swing 46c in 1h (max 20c)"
    b2 = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    monkeypatch.setattr(pm, "price_history", lambda tok, start, end=None: [(now - 1800, 0.80)])
    assert b2.swing_why("c1", info, 0.86, now) is None


def test_cash_flows_count_the_wallets_own_activity():
    act = [{"type": "TRADE", "side": "BUY", "usdc_size": 5.85, "timestamp": 110},
           {"type": "TRADE", "side": "SELL", "usdc_size": 1.95, "timestamp": 150},
           {"type": "REWARD", "usdc_size": 3.84, "timestamp": 160},
           {"type": "TRADE", "side": "SELL", "usdc_size": 9.0, "timestamp": 500}]     # outside
    assert round(history.cash_flows(act, 100, 200), 2) == -0.06


def test_deposit_moves_the_baseline_and_whole_balance_is_read_again(tmp_path, monkeypatch):
    cfg = config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, funder="0xabc",
                            bankroll=12.0, bankroll_all=True, stop_loss="20%", max_markets=2)
    b = bot_mod.Bot(cfg)
    b.state.data["start_equity"] = 12.0
    monkeypatch.setattr(history, "fetch_activity", lambda addr, **k: [
        {"type": "TRADE", "side": "BUY", "usdc_size": 2.0, "timestamp": 1100}])
    monkeypatch.setattr(b, "whole_balance", lambda: 26.0)
    b.check_balance(12.0, 1000)
    b.check_balance(24.0, 1300)                # +$14 deposited, $2 spent on a buy in that window
    assert b.state.data.get("deposits") is None           # judged one window late
    b.check_balance(24.0, 1600)
    assert b.state.data["deposits"] == 14.0
    assert b.state.data["start_equity"] == 26.0
    assert events(tmp_path, "deposit")[0]["usdc"] == 14.0
    assert cfg.bankroll == 26.0 and cfg.max_market_usd == round((26.0 - 1.04) / 2, 2)
    assert cfg.max_loss == 5.2                             # 20% of start + deposits


def test_small_cash_differences_are_not_deposits(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, funder="0x"))
    b.state.data["start_equity"] = 12.0
    monkeypatch.setattr(history, "fetch_activity", lambda addr, **k: [])
    for t, c in ((0, 12.0), (300, 12.4), (600, 12.4)):
        b.check_balance(c, t)
    assert "deposits" not in b.state.data


def test_no_hedge_and_close_requests(tmp_path):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, hedge_after_s=60))
    info = pm.MarketInfo("c1", "p256", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    b.infos = {"c1": info}
    book = Book(bids=[(0.06, 100)], asks=[(0.07, 100)])
    (tmp_path / "no_hedge.json").write_text(json.dumps({"p256|YES": 1}))
    pos = {"y": 39.0}
    b.held_since["y"] = time.time() - 600
    b.position_actions(pos, {"c1": book})
    assert b.no_hedge == {"p256|YES"}
    b.check_hedges(pos, {"c1": book})
    assert not events(tmp_path, "hedge")                  # kept: no hedge
    (tmp_path / "close-p256_YES-1.req").write_text("p256|YES")
    b.position_actions(pos, {"c1": book})
    assert not list(tmp_path.glob("close-*.req"))
    ev = events(tmp_path, "manual_close")
    assert ev and ev[0]["market"] == "p256" and ev[0]["note"] == "not live: nothing to sell"
    assert b.pos_stop_until["c1"] > time.time()           # no new buys there for the cooldown


def test_markets_totals_and_position_key():
    cost, est, roi = cp.markets_totals([(5.0, 2.0), (10.0, 1.0), (None, None)])
    assert (cost, est, round(roi, 2)) == (15.0, 3.0, 0.2)
    assert cp.markets_totals([]) == (0, 0, None)
    assert cp.position_key({"market": "p256", "token": "yes"}) == "p256|YES"
    assert cp.slug_of_iid("m:__total__") == ""


def test_big_drop_is_held_instead_of_market_sold(tmp_path):
    """v1.43: a hedge due with the bid 20%+ under entry keeps the shares until HOLD_MAX_H."""
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, hedge_after_s=180, passive_exit_s=0))
    info = pm.MarketInfo("c1", "p256", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    b.infos = {"c1": info}
    b.entry["y"] = 0.15
    crash = Book(bids=[(0.065, 100)], asks=[(0.075, 100)])
    pos = {"y": 39.0}
    b.held_since["y"] = time.time() - 300
    b.check_hedges(pos, {"c1": crash})
    assert not events(tmp_path, "hedge") and events(tmp_path, "hedge_held")[0]["drop"] == 0.567
    assert b.pos_stop_until["c1"] > time.time() + 3600      # no buys there while holding
    b.check_hedges(pos, {"c1": crash})
    assert len(events(tmp_path, "hedge_held")) == 1         # logged once
    b.held_since["y"] = time.time() - 7 * 3600              # past HOLD_MAX_H: sell at market now
    b.check_hedges(pos, {"c1": crash})
    assert events(tmp_path, "hedge")


def test_small_drop_is_still_hedged(tmp_path):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, hedge_after_s=180, passive_exit_s=0))
    info = pm.MarketInfo("c1", "m", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    b.infos = {"c1": info}
    b.entry["y"] = 0.15
    b.held_since["y"] = time.time() - 300
    b.check_hedges({"y": 20.0}, {"c1": Book(bids=[(0.13, 100)], asks=[(0.14, 100)])})
    assert events(tmp_path, "hedge") and not events(tmp_path, "hedge_held")


def test_big_drop_hold_result_is_tracked(tmp_path):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, hedge_after_s=180, passive_exit_s=0))
    info = pm.MarketInfo("c1", "p256", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    b.infos = {"c1": info}
    b.entry["y"] = 0.15
    b.held_since["y"] = time.time() - 300
    b.check_hedges({"y": 39.0}, {"c1": Book(bids=[(0.065, 100)], asks=[(0.075, 100)])})
    assert b.state.data["holds"]["y"]["bid_at_hold"] == 0.065
    b.fill_px["y"] = (time.time(), "SELL", 0.11)             # the resting sell filled later
    b.check_hedges({"y": 0.0}, {"c1": Book(bids=[(0.10, 100)], asks=[(0.12, 100)])})
    assert b.state.data["holds"] == {}
    r = events(tmp_path, "hold_result")[0]
    assert r["exit_price"] == 0.11 and r["saved_vs_market_sell"] == 1.755
    assert cp.holds_summary(str(tmp_path / "holds.csv")) == (1, 1.755)


def test_deposit_made_before_a_restart_is_found(tmp_path, monkeypatch):
    """v1.44: Dec 4, $11 deposited at 03:47 UTC while v1.41 ran (no deposit check); the bot was
    restarted on v1.43 and the Results tab still counted it as profit."""
    (tmp_path / "equity.csv").write_text("ts,cash,equity,pnl\n2026-12-03T23:46:49Z,12.8265,12.8265,0.0\n")
    cfg = config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, funder="0xabc")
    b = bot_mod.Bot(cfg)
    b.state.data.update(start_equity=12.826494, started="2026-12-03T23:46:49Z")
    t_start = 1796341609.0                               # 23:46:49Z
    act = [{"type": "REWARD", "usdc_size": 3.8449, "timestamp": t_start + 800},
           {"type": "TRADE", "side": "BUY", "usdc_size": 5.0862, "timestamp": t_start + 11000}]
    monkeypatch.setattr(history, "fetch_activity", lambda addr, **k: act)
    now = t_start + 17000
    b.seed_balance(22.5852, now)
    b.check_balance(22.5852, now + 300)                  # the window from the first row to the restart
    assert b.state.data["deposits"] == round(22.5852 - 12.8265 - 3.8449 + 5.0862, 2)
    assert round(b.state.data["start_equity"], 2) == round(12.826494 + b.state.data["deposits"], 2)
    assert b.state.data["deposits_checked"] == [now, 22.5852]


def test_activity_error_keeps_the_window_for_later(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, funder="0x"))
    b.state.data["start_equity"] = 12.0
    def boom(addr, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(history, "fetch_activity", boom)
    for t, c in ((0, 12.0), (300, 23.0), (600, 23.0)):
        b.check_balance(c, t)
    monkeypatch.setattr(history, "fetch_activity", lambda addr, **k: [])
    b.check_balance(23.0, 900)
    assert b.state.data["deposits"] == 11.0


def test_tick_log_records_trades_and_top_changes(tmp_path):
    from rewards_bot.stream import Feed, TickLog
    ticks = TickLog(tmp_path / "ticks")
    feed = Feed(ticks=ticks)
    feed.assets = ["tokA"]
    ticks.ours["tokA"] = 0.18
    feed.handle("market", {"event_type": "last_trade_price", "asset_id": "tokA", "price": "0.17",
                           "size": "120", "side": "SELL", "timestamp": "1796353389000"})
    feed.handle("market", {"event_type": "last_trade_price", "asset_id": "other", "price": "0.5",
                           "size": "1", "side": "BUY"})
    for _ in range(2):                                  # the same top twice: logged once
        feed.handle("market", {"event_type": "price_change", "price_changes": [
            {"asset_id": "tokA", "price": "0.17", "side": "BUY", "size": "0", "best_bid": "0.16",
             "best_ask": "0.19"}]})
    ticks.close()
    lines = [json.loads(x) for f in (tmp_path / "ticks").glob("*.jsonl") for x in f.read_text().splitlines()]
    assert [r["k"] for r in lines] == ["trade", "top"]
    assert lines[0]["price"] == 0.17 and lines[0]["size"] == 120 and lines[0]["our_bid"] == 0.18
    assert lines[1]["bid"] == 0.16 and lines[1]["ask"] == 0.19


def test_old_tick_days_are_compressed(tmp_path):
    from rewards_bot.stream import TickLog
    d = tmp_path / "ticks"
    d.mkdir()
    (d / "2000-01-01.jsonl").write_text('{"k":"top"}\n')
    t = TickLog(d)
    t.write({"k": "trade"})
    t.close()
    assert (d / "2000-01-01.jsonl.gz").exists() and not (d / "2000-01-01.jsonl").exists()


def test_run_clock_knows_when_the_session_started(tmp_path):
    p = tmp_path / "equity.csv"
    p.write_text("ts,cash,equity,pnl\n2026-12-03T23:46:49Z,12,12,0\n2026-12-03T23:47:09Z,12,12,0\n")
    c = cp.RunClock(str(p))
    c.update()
    assert c.first == cp.to_epoch("2026-12-03T23:46:49Z") and c.secs == 20
