"""v1.46: big-drop hold stays on, small fills sell at entry + 1c, hedge timer survives a restart,
stop-loss keeps selling held shares and can be started again, markets blocked by hand."""
import json
import time

from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm
from rewards_bot import scanner
from rewards_bot.strategy import Book


def events(tmp_path, kind):
    path = tmp_path / "events.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines() if f'"event": "{kind}"' in x] \
        if path.exists() else []


def make(tmp_path, **kw):
    cfg = config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, hedge_after_s=180, passive_exit_s=0, **kw)
    b = bot_mod.Bot(cfg)
    info = pm.MarketInfo("c1", "amazon", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)
    b.infos = {"c1": info}
    return b


def book(bid):
    return {"c1": Book(bids=[(bid, 100)], asks=[(round(bid + 0.02, 2), 100)])}


def test_big_drop_hold_stays_on_when_the_bid_comes_back_part_way(tmp_path):
    """Dec 5: Amazon NO bought at 0.28, held at 0.20, sold at 0.23 an hour later once the drop
    was under 20%. The hold now stays until the resting sell fills or HOLD_MAX_H passes."""
    b = make(tmp_path)
    b.entry["y"] = 0.28
    b.held_since["y"] = time.time() - 600
    b.check_hedges({"y": 26.0}, book(0.20))
    assert events(tmp_path, "hedge_held") and "y" in b.state.data["holds"]
    b.check_hedges({"y": 26.0}, book(0.23))                 # 18% under entry now
    assert not events(tmp_path, "hedge")
    assert b.state.data["holds"]["y"]["last_bid"] == 0.23
    b.held_since["y"] = time.time() - b.cfg.hold_max_s - 1    # held too long: sell at market
    b.check_hedges({"y": 26.0}, book(0.23))
    assert events(tmp_path, "hedge")


def test_fill_under_the_order_minimum_sells_at_entry_plus_1c(tmp_path):
    """Dec 4: 4 SHA-256 shares at 0.13 saw 0.14 but could not get a resting sell (5-share minimum)."""
    b = make(tmp_path)
    b.entry["y"] = 0.13
    b.check_hedges({"y": 4.0}, book(0.13))
    assert not events(tmp_path, "small_exit")
    b.check_hedges({"y": 4.0}, book(0.14))
    r = events(tmp_path, "small_exit")[0]
    assert r["bid"] == 0.14 and r["size"] == 4.0
    (tmp_path / "x").mkdir()
    b2 = make(tmp_path / "x")
    b2.entry["y"] = 0.13
    b2.check_hedges({"y": 26.0}, book(0.14))                 # 5+ shares: the resting sell does it
    assert not events(tmp_path / "x", "small_exit")


def test_hedge_timer_survives_a_restart(tmp_path):
    b = make(tmp_path)
    b.entry["y"] = 0.16
    b.check_hedges({"y": 26.0}, book(0.16))
    first = b.held_since["y"]
    assert json.loads((tmp_path / "state.json").read_text())["held_since"]["y"] == round(first, 1)
    b2 = make(tmp_path)
    assert b2.held_since["y"] == round(first, 1)
    b2.held_since["y"] -= 200                                  # 3+ min since the first look
    b2.entry["y"] = 0.16
    b2.check_hedges({"y": 26.0}, book(0.15))
    assert events(tmp_path, "hedge")
    b2.check_hedges({}, book(0.15))                            # sold: forgotten
    assert "y" not in json.loads((tmp_path / "state.json").read_text())["held_since"]


def test_stop_loss_keeps_selling_then_stops_and_can_start_again(tmp_path):
    b = make(tmp_path, max_loss=5.0)
    assert b.stop_loss_check(-6.0, 10.0, {"y": 20.0}) is False      # fired, but shares held: keep going
    assert b.state.stopped and b.running and b.run_state() == "stop_exit"
    assert "no new buys" in events(tmp_path, "STOP_LOSS")[0]["note"]
    assert b.stop_loss_check(-6.0, 10.0, {}) is True                 # nothing held: stop
    assert not b.running
    b.resume_file.write_text("")                                    # the panel's Start
    b.check_resume()
    assert not b.state.stopped and not b.resume_file.exists()
    b.running = True
    assert b.stop_loss_check(-6.5, 10.0, {}) is False               # the limit counts from -6.5
    assert b.state.data["stop_floor"] == -6.5 and events(tmp_path, "stop_loss_cleared")
    assert b.stop_loss_check(-11.0, 10.0, {"y": 1}) is False and not b.state.stopped
    b.stop_loss_check(-11.6, 10.0, {"y": 1})
    assert b.state.stopped


def test_market_blocked_by_hand(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    b = make(state)
    (tmp_path / "blocked_markets.json").write_text(json.dumps({"amazon": {"condition_id": "c1"}}))
    b.load_blocked()
    assert b.is_blocked(b.infos["c1"]) and "c1" in b.cfg.blocked
    m = {"market_slug": "amazon", "condition_id": "c1", "question": "q", "tokens": []}
    assert scanner.prefilter(m, b.cfg, None) == "blocked by hand"
    (tmp_path / "blocked_markets.json").write_text("{}")
    b.blocked_mtime = None
    b.load_blocked()
    assert not b.is_blocked(b.infos["c1"])


def test_fast_check_floor():
    assert config_mod._fast(0.1) == 0.25 and config_mod._fast(0) == 0.0 and config_mod._fast(0.5) == 0.5


# ---- panel ----
import tkinter as tk  # noqa: E402

import pytest  # noqa: E402

import control_panel as cp  # noqa: E402


def test_times_are_shown_in_utc_minus_3():
    t = 1796362551.0                                          # 2026-12-04 05:35:51 UTC
    assert cp.fmt_time(t, "%d %b %H:%M") == "04 Dec 02:35"
    assert cp.localize_text("stopped at 2026-12-04T05:35:51Z") == "stopped at 04 Dec 02:35:51"
    assert cp.local_day(1796346000.0) == "2026-12-03"          # 01:00 UTC Dec 4 = 22:00 Dec 3 here
    assert cp.localize_text("no Z here") == "no Z here"


def test_sort_keys_read_money_durations_and_dates():
    k = cp.sort_key
    assert k("-$1.04") < k("+$0.02") < k("$3.51")
    assert k("3m 9s") < k("16m 57s") < k("1h 1m") < k("3d 0h 18m")
    assert k("03 Dec 2026 23:05") < k("04 Dec 2026 02:35")
    assert k("-15.6%") < k("+5.6%")
    assert k("17 (10)") == (0, 17.0)
    assert k("-")[0] == 2 and k("Amazon")[0] == 1


def test_apply_sort_two_keys_keeps_total_last():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    tree = tk.ttk.Treeview(root, columns=("a", "b"), show="headings")
    for v in (("x", "$2"), ("y", "$1"), ("x", "$1"), ("Total", "$4")):
        tree.insert("", "end", values=v, tags=("total",) if v[0] == "Total" else ())
    cp._SORTS[str(tree)] = [("a", True), ("b", False)]
    cp.apply_sort(tree)
    assert [tree.item(i, "values")[:2] for i in tree.get_children()] == \
        [("y", "$1"), ("x", "$1"), ("x", "$2"), ("Total", "$4")]
    root.destroy()


def test_by_day_rows_split_pnl_and_keep_deposits_out():
    rows = [(1796356800.0 + 3600, 10, 10, 0.0), (1796356800.0 + 7200, 21, 21, 11.0),   # +11 deposit seen
            (1796356800.0 + 90000, 20, 20, -1.0)]                                       # next day: found
    sm = {"start": rows[0][0], "end": rows[-1][0], "eq_days": cp.equity_days(rows), "pnl_base": -1.0,
          "transfers": [(rows[-1][0], 11.0)], "fill_days": {"2026-12-04": [2, 1]},
          "paid_days": {"2026-12-04": 3.0}}
    out = {r["day"]: r for r in cp.daily_rows([sm], [(1796356800.0 + 80000, 3.0)])}
    assert round(sum(r["trading"] for r in out.values()), 2) == -1.0 - 3.0     # payout is not trading
    assert out["2026-12-04"]["earned"] == 3.0 and out["2026-12-04"]["fills"] == 2
    assert out[cp.local_day(rows[-1][0])]["transfers"] == 11.0


def test_reward_calibration_from_finished_days():
    t0 = 1796256000.0                                        # 2026-12-03 00:00 UTC
    ev = [{"event": "quote", "market": "m", "_epoch": t0 + i * 60, "est_reward_day": 10.0} for i in range(1441)]
    ev.append({"event": "rewards", "date": "2026-12-03", "_epoch": t0 + 90000,
               "data": [{"earnings": 8.0}]})
    f, days, est, got = cp.reward_calibration(ev, now=t0 + 2 * 86400)
    assert days == 1 and round(est, 1) == 10.0 and got == 8.0 and round(f, 2) == 0.8
    assert cp.reward_calibration(ev, now=t0 + 3600) is None   # the day isn't over


def test_fills_rows_come_from_the_wallet_and_show_the_exit_order():
    wallet = [{"opened": 5.0, "slug": "amazon", "token": "NO", "size": 26.0, "buy": 0.28, "now_price": 0.24,
               "est_rewards": 0.06}]
    fills = [{"_epoch": 1.0, "market": "other", "token": "YES", "side": "BUY", "size": 20, "price": 0.1}]
    rows = cp.open_position_rows(fills, wallet)
    assert [r["slug"] for r in rows] == ["amazon"] and rows[0]["now"] == 0.24
    assert cp.open_position_rows(fills, None)[0]["slug"] == "other"          # before the wallet loads
    q = {"on_book": ["BUY YES 20@0.15", "SELL NO 26@0.29"]}
    assert cp.exit_order_text(q, "NO") == "sell 26 @ 0.29" and cp.exit_order_text(q, "YES") == "-"
