"""v1.57: analysis data files (fills + markouts, markets per day, scans), results count rewards
received only, Bot run time per day, and the data behind the new Results charts."""
import csv
import gzip
import json
import time

import pytest

import control_panel as cp
from rewards_bot import bot as bot_mod, polymarket as pm
from rewards_bot.datalog import DataLog, book_context
from rewards_bot.strategy import Book
from test_v155 import feed, live_bot

INFO = pm.MarketInfo("c1", "mkt", "q", "Y", "N", 0.01, 5, 20, 3.5, 20.0, True, None)


def book():
    return Book.from_raw({"bids": [{"price": "0.40", "size": "100"}, {"price": "0.37", "size": "50"}],
                          "asks": [{"price": "0.42", "size": "30"}, {"price": "0.48", "size": "10"}]})


def rows(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_book_context_reads_both_tokens():
    yes = book_context(book(), "YES", 0.40)
    assert yes["mid"] == 0.41 and yes["spread"] == 0.02 and yes["level_at_price"] == 100
    assert yes["bid_depth_2c"] == 40.0 and yes["ask_depth_5c"] == 12.6       # 0.48 is 7c out
    no = book_context(book(), "NO", 0.58)                  # a NO bid at 0.58 is a YES ask at 0.42
    assert no["token_bid"] == 0.58 and no["token_ask"] == 0.6 and no["level_at_price"] == 30


def test_fill_row_and_markouts(tmp_path):
    d = DataLog(tmp_path)
    t0 = 1_800_000_000.0
    fid = d.fill(INFO, "YES", "BUY", 10, 0.40, 10, book=book(), taker={"taker_size": 120, "taker_price": 0.40},
                 pause="price jump", scan={"est_day": 1.5, "sells_day": 3}, picked_at=t0 - 600, now=t0)
    r = rows(tmp_path / "fills.csv")[0]
    assert r["fill_id"] == fid and r["market"] == "mkt" and r["taker_size"] == "120"
    assert r["scan_est_day"] == "1.5" and r["picked_min_ago"] == "10.0" and r["pause"] == "price jump"
    calls = []
    d.markouts(lambda cid, tok: calls.append(tok) or 0.38, lambda *a: "0xabc", now=t0 + 120)
    m = rows(tmp_path / "markouts.csv")
    assert {x["what"] for x in m} == {"mid_1m", "taker_wallet"} and calls == ["YES"]
    # a restart keeps what is still due
    d2 = DataLog(tmp_path)
    assert len(d2.pending) == 5
    d2.markouts(lambda cid, tok: None, now=t0 + 400)          # no price yet: tried again later
    assert len(d2.pending) == 5
    d2.markouts(lambda cid, tok: None, now=t0 + 400 + 600)    # given up after 10 min, written empty
    assert len(d2.pending) == 4                               # the 5 min one


def test_markets_daily_merges_runs(tmp_path):
    now = 1_800_000_000.0
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    d = DataLog(tmp_path)
    d.market_tick("mkt", 60, "two", est_day=86.4, size=20, dist_c=1.0, now=now)
    d.market_tick("mkt", 30, "paused", "price jump", now=now)
    d.flush(now)
    d.market_tick("mkt", 60, "one", est_day=86.4, size=10, dist_c=3.0, now=now)
    d.flush(now)
    r = rows(tmp_path / "markets_daily" / f"{day}.csv")[0]
    assert r["secs_two_sided"] == "60" and r["secs_one_sided"] == "60" and r["secs_paused"] == "30"
    assert json.loads(r["pause_reasons"]) == {"price jump": 30}
    assert float(r["avg_order_shares"]) == 15 and float(r["avg_dist_c"]) == 2 and float(r["est_rewards"]) == 0.12


def test_scans_on_pick_change_or_every_10_min_and_old_days_gzipped(tmp_path):
    d = DataLog(tmp_path)
    t = 1_800_000_000.0
    res = {"picks": ["a"], "candidates": [{"condition_id": "a", "slug": "a", "est_day": 2, "picked": True}]}
    d.scan(res, now=t)
    d.scan(res, now=t + 60)                                   # same picks, 1 min later: nothing
    d.scan(dict(res, picks=["b"]), now=t + 120)               # new picks: written
    day = time.strftime("%Y-%m-%d", time.gmtime(t))
    assert len(rows(tmp_path / "scans" / f"{day}.csv")) == 2
    d.scan(res, now=t + 86400)
    assert (tmp_path / "scans" / f"{day}.csv.gz").exists() and not (tmp_path / "scans" / f"{day}.csv").exists()
    with gzip.open(tmp_path / "scans" / f"{day}.csv.gz", "rt") as f:
        assert len(list(csv.DictReader(f))) == 2


def test_live_fill_writes_the_data_row(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.last_books = {"m": book()}
    b.last_taker = {"Y": {"taker_size": 50, "taker_price": 0.4, "ts": time.time()}}
    b.note_live_fills({}, {"m": 0.41})
    b.note_live_fills({"Y": 10.0}, {"m": 0.41})
    r = rows(b.data.dir / "fills.csv")[0]
    assert b.data.dir == tmp_path / "data" or b.data.dir.name == "data"
    assert r["token"] == "YES" and r["side"] == "BUY" and r["taker_size"] == "50" and r["spread"] == "0.02"


def test_match_taker_picks_the_closest_trade():
    ts = 1000.0
    tape = [{"timestamp": 900, "outcome": "Yes", "price": 0.40, "size": 10, "proxyWallet": "0xold"},
            {"timestamp": 990, "outcome": "No", "price": 0.60, "size": 10, "proxyWallet": "0xno"},
            {"timestamp": 960, "outcome": "Yes", "price": 0.40, "size": 10, "proxyWallet": "0xyes"}]
    assert bot_mod.match_taker(tape, ts, "YES", 0.40, 10) == "0xyes"
    assert bot_mod.match_taker([], ts, "YES") == ""


def test_rewards_per_market_logged_on_change(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    client.get_earnings_for_user_for_day = lambda day: [{"condition_id": "m", "earnings": 0.5},
                                                        {"condition_id": "m", "earnings": 0.25},
                                                        {"condition_id": "z", "earnings": 0}]
    b.log_rewards_markets("2026-12-09")
    b.log_rewards_markets("2026-12-09")
    ev = [json.loads(l) for l in (b.cfg.state_dir / "events.jsonl").read_text().splitlines()]
    rm = [e for e in ev if e["event"] == "rewards_markets"]
    assert len(rm) == 1 and rm[0]["markets"] == {"m": {"slug": "mkt", "earnings": 0.75}}
    assert cp.rewards_by_market([dict(rm[0], _epoch=1)]) == {"2026-12-09": {"mkt": 0.75}}


def test_totals_count_rewards_received_only():
    s = {"pnl": -2.0, "rewards": 9.0, "received": 5.0, "start_equity": 50.0, "secs": 7200, "total": 7.0}
    tot = {"pnl": -2.0, "received": 5.0, "start_equity": 50.0, "secs": 7200}
    cp.count_received([s], tot)
    assert s["total"] == 3.0 and s["roi"] == pytest.approx(0.06) and s["per_h"] == 1.5
    assert tot["total"] == 3.0 and tot["won"] == 1


def test_by_day_run_time_and_received_total():
    day = "2026-12-09"
    sm = {"start": 0, "end": 1, "eq_days": {day: (-1.0, 40.0)}, "run_days": {day: 5400.0},
          "paid_days": {day: 4.0}}
    out = cp.daily_rows([sm])
    assert out[0]["run_secs"] == 5400.0 and out[0]["total"] == -1.0       # earned but not received: not counted


def test_chart_data():
    rows = [{"day": "2026-12-02", "trading": -1.0, "received": 3.0}, {"day": "2026-11-30", "trading": 1.0,
                                                                        "received": 0.0}]
    assert cp.rewards_vs_fills(rows, 2026, 12) == [("2026-12-02", 3.0, -1.0, 2.0)]
    rew = cp.market_rewards({"2026-12-01": {"a": 1.0}}, {"2026-12-01": {"a": 9.0}, "2026-12-02": {"b": 2.0}},
                            0.5, 2026, 12)
    assert rew == {"a": (1.0, False), "b": (1.0, True)}       # real split wins; else estimate x factor
    t = time.mktime((2026, 12, 3, 12, 0, 0, 0, 0, -1))
    closed = [{"slug": "a", "pnl": -3.0, "opened": t, "closed": t}, {"slug": "c", "pnl": 0.5, "opened": t, "closed": t}]
    pnl = cp.market_pnl(closed, rew, 2026, 12)
    assert [r[0] for r in pnl] == ["b", "c", "a"]
    daily = {"a": {"hours": 2.0, "fills": 4, "est": 1.0}, "z": {"hours": 0.1, "fills": 0, "est": 0}}
    assert cp.scatter_points(daily, pnl) == [("a", 2.0, 0.5, 2.0, -2.0)]
    cells = cp.heat_cells(closed, 2026, 12)
    assert sum(n for _, n in cells.values()) == 2 and sum(v for v, _ in cells.values()) == -3.0
    assert cp.toggle_hidden(set(), "x") == {"x"} and cp.toggle_hidden({"x"}, "x") == set()


def test_read_markets_daily(tmp_path):
    (tmp_path / "markets_daily").mkdir()
    for day in ("2026-12-01", "2026-12-02", "2026-11-30"):
        with open(tmp_path / "markets_daily" / f"{day}.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["day", "market", "secs_two_sided", "secs_one_sided", "fills", "est_rewards"])
            w.writerow([day, "a", 3600, 1800, 2, 0.5])
    out = cp.read_markets_daily(str(tmp_path), 2026, 12)
    assert out == {"a": {"hours": 3.0, "fills": 4, "est": 1.0}}


def test_all_charts_draw_and_a_legend_click_hides_a_series(tmp_path):
    from test_v153 import FakeCanvas, FakeLabel
    t = object.__new__(cp.ResultsTab)
    t.app = type("A", (), {"font": "Arial"})()
    t.cal, t.graph, t.rvf, t.mkt, t.scat, t.heat = (FakeCanvas() for _ in range(6))
    t.month_lbl, t.hidden, t.data_dir, t.month = FakeLabel(), {}, str(tmp_path), (2026, 12)
    ts = time.mktime((2026, 12, 3, 12, 0, 0, 0, 0, -1))
    t.hist = {"closed": [{"slug": "a", "pnl": -1.0, "opened": ts, "closed": ts}],
              "rewards_markets": {"2026-12-03": {"a": 2.0}}}
    t.day_rows = [{"day": "2026-12-03", "trading": -1.0, "received": 2.0, "total": 1.0}]
    t.draw_charts()
    for c in (t.graph, t.rvf, t.mkt, t.heat):
        assert not any("could not draw" in str(k.get("text")) for n, a, k in c.items)
    bars = lambda: sum(1 for n, *_ in t.rvf.items if n == "create_rectangle")
    before = bars()
    t.toggle("rvf", "rec", t.draw_rvf)
    assert bars() == before - 1 and t.hidden["rvf"] == {"rec"}


def test_v158_more_charts_closed_are_skipped_and_pnl_starts_at_zero():
    from test_v153 import FakeCanvas, FakeLabel
    t = object.__new__(cp.ResultsTab)
    t.app = type("A", (), {"font": "Arial"})()
    t.cal, t.graph, t.rvf = FakeCanvas(), FakeCanvas(), FakeCanvas()
    t.mkt = t.scat = t.heat = None                  # More charts window closed
    t.month_lbl, t.hidden, t.hist, t.data_dir, t.month = FakeLabel(), {}, {}, "", (2026, 12)
    t.day_rows = [{"day": "2026-12-01", "trading": -9.0, "received": 0.0, "total": -9.0}]
    t.draw_charts()
    assert cp.cumulative_pnl(t.day_rows)[0] == ("2026-11-30", 0.0, 0.0)
    assert sum(1 for n, *_ in t.graph.items if n == "create_line") >= 7
