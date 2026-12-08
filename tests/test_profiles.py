"""The panel runs several bots (tabs); each must only see and stop its own process."""
import json
import os

import pytest

cp = pytest.importorskip("control_panel")


def exe(*words):
    path = os.path.join(cp.BASE_DIR, "PolyRewardsBot.exe")
    return " ".join([f'"{path}"', *words])


def test_bot_key():
    assert cp.bot_key(exe("--run-bot")) == cp.MAIN_KEY
    assert cp.bot_key(exe("--run-bot", "--bot", "500")) == "500"
    assert cp.bot_key("python -m rewards_bot.bot run --bot 500") == "500"


def test_each_profile_owns_only_its_bot(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", True)
    main, paper, big = cp.OLD_PROFILES
    (live,) = cp.PROFILES
    assert main.owns(exe("--run-bot")) and not big.owns(exe("--run-bot"))
    assert big.owns(exe("--run-bot", "--bot", "500")) and not main.owns(exe("--run-bot", "--bot", "500"))
    assert live.owns(exe("--run-bot", "--bot", "live")) and not paper.owns(exe("--run-bot", "--bot", "live"))
    assert paper.owns(exe("--run-bot", "--bot", "paper")) and not live.owns(exe("--run-bot"))


def test_live_tab_comes_first_and_old_tabs_are_gone():
    assert [p.key for p in cp.PROFILES] == ["live"]                # paper bot removed in v1.30
    assert cp.profile_by_key("paper").title == "Paper"            # still found for a leftover bot
    assert cp.profile_by_key("500").title == "$500 bot"          # still found for a leftover bot
    assert cp.profile_by_key("500").state_dir.endswith(os.path.join("paper-500", "state"))


def test_bots_from_other_folders_are_ignored(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", True)
    main, _, big = cp.OLD_PROFILES
    # the pre-1.4 paper-500 folder had its own copy of the exe
    other = '"' + os.path.join(cp.BASE_DIR, "paper-500", "PolyRewardsBot.exe") + '" --run-bot'
    assert not main.owns(other) and not big.owns(other)
    elsewhere = os.path.join(os.path.dirname(cp.BASE_DIR), "POLY COPY", "bot")
    assert not main.owns(f'"{elsewhere}{os.sep}PolyRewardsBot.exe" --run-bot')
    assert not main.owns("python -m rewards_bot.bot run")          # exe panel: not ours


def test_source_panel_owns_its_venv(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", False)
    venv_py = os.path.join(cp.BASE_DIR, ".venv", "bin", "python")
    assert cp.OLD_PROFILES[0].owns(f"{venv_py} -u -m rewards_bot.bot run")
    assert cp.OLD_PROFILES[2].owns(f"{venv_py} -u -m rewards_bot.bot run --bot 500")
    assert cp.OLD_PROFILES[0].owns("python -m rewards_bot.bot run")     # the old start_paper.bat
    assert cp.OLD_PROFILES[1].owns(f"{venv_py} -u -m rewards_bot.bot run --bot paper")


def test_500_settings(monkeypatch):
    monkeypatch.setattr(cp, "read_env", lambda: {"BOT500_MAX_MARKETS": "15", "BANKROLL": "100"})
    main, _, big = cp.OLD_PROFILES
    env = big.settings()
    assert env["BANKROLL"] == "500" and env["MAX_LOSS"] == "50" and env["MAX_MARKETS"] == "15"
    assert env["STATE_DIR"] == big.state_dir != main.state_dir
    assert main.settings() == {}
    assert big.setting("BANKROLL", 100) == 500 and main.setting("BANKROLL", 1) == 100
    assert "Live (REAL MONEY)" not in big.modes


def test_only_the_live_tab_trades_live():
    live = [p.key for p in cp.PROFILES if "Live (REAL MONEY)" in p.modes]
    assert live == ["live"]
    p = cp.profile_by_key("live")
    assert p.sizable and p.settings()["STATE_DIR"] == p.state_dir


def test_bankroll_choice_scales_the_settings():
    p = cp.profile_by_key("live")
    try:
        p.chosen = {k.upper(): f"{v:g}" for k, v in cp.live_sizing(25).items()}
        env = p.settings()
        assert (env["BANKROLL"], env["RESERVE"], env["MAX_MARKETS"], env["MAX_MARKET_USD"],
                env["MAX_LOSS"]) == ("25", "1", "4", "6", "2.5")
        p.chosen = {k.upper(): f"{v:g}" for k, v in cp.live_sizing(100).items()}
        env = p.settings()
        assert (env["RESERVE"], env["MAX_MARKET_USD"], env["MAX_LOSS"]) == ("4", "24", "10")
        p.chosen = {"BANKROLL": "all", "MAX_MARKETS": "4"}
        assert "whole account balance" in p.summary()
    finally:
        p.chosen = {}


def test_panel_and_bot_size_the_same_way():
    from rewards_bot import config
    for amount in (5, 25, 37.5, 500):
        assert cp.live_sizing(amount) == config.live_sizing(amount)


def test_live_tab_only_trades_live():
    assert cp.profile_by_key("live").modes == ["Live (REAL MONEY)"]


def test_stop_loss_can_be_typed():
    assert cp.stop_loss_usd("10%", 25) == 2.5
    assert cp.stop_loss_usd("$3", 25) == 3.0
    assert cp.stop_loss_usd("4,5", 25) == 4.5
    assert cp.stop_loss_usd("", 25) == 2.5
    assert cp.live_sizing(30, stop_loss="20%")["max_loss"] == 6.0
    p = cp.profile_by_key("live")
    try:
        p.chosen = {"BANKROLL": "all", "MAX_MARKETS": "4", "STOP_LOSS": "$3"}
        assert "stop-loss at -$3" in p.summary()
        p.chosen["STOP_LOSS"] = "15%"
        assert "stop-loss at -15%" in p.summary()
    finally:
        p.chosen = {}


def test_bot_process_keeps_the_panel_choice():
    """Before v1.14 the bot process put the tab defaults back over the choice, so
    "Whole balance" ran as the $25 default."""
    p = cp.profile_by_key("live")
    env = {"BANKROLL": "all", "STOP_LOSS": "$3"}
    cp.fill_env(p, env)
    assert env["BANKROLL"] == "all" and env["STOP_LOSS"] == "$3"
    assert env["MAX_MARKETS"] == "4" and env["STATE_DIR"] == p.state_dir


def test_panel_and_bot_stop_loss_agree():
    from rewards_bot import config
    for spec in ("10%", "$2", "7.5", "", "25%"):
        assert cp.stop_loss_usd(spec, 40) == config.stop_loss_usd(spec, 40)


def test_paid_rewards_are_summed():
    assert cp.paid_total([{"earnings": 0.12}, {"earnings": "0.08"}, {"x": 1}]) == pytest.approx(0.2)
    assert cp.paid_total({"data": [{"earnings": 1}]}) == 1
    assert cp.paid_total(None) == 0


def test_live_tab_checks_for_jumps_every_quarter_second():
    assert cp.profile_by_key("live").settings()["FAST_CHECK_S"] == "0.25"     # v1.46 (was 0.5)
    assert "FAST_CHECK_S" not in cp.profile_by_key("500").settings()


def write_session(d, rows, events):
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "equity.csv"), "w") as f:
        f.write("ts,cash,equity,pnl\n")
        for ts, cash, eq, pnl in rows:
            f.write(f"{ts},{cash},{eq},{pnl}\n")
    import json
    with open(os.path.join(d, "events.jsonl"), "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def test_lifetime_results_add_up_sessions(tmp_path):
    p = cp.BotProfile("live", "Live", str(tmp_path / "live"))
    write_session(os.path.join(p.archive, "2026-12-03_010000"),
                  [("2026-12-03T00:00:00Z", 25, 25, 0), ("2026-12-03T01:00:00Z", 20, 24, -1)],
                  [{"event": "start", "mode": "live"}, {"event": "fill", "side": "BUY"},
                   {"event": "rewards", "date": "2026-12-03", "data": [{"earnings": 0.5}]}])
    write_session(p.state_dir,
                  [("2026-12-03T02:00:00Z", 24, 24, 0), ("2026-12-03T02:02:00Z", 24, 24.5, 0.5),
                   ("2026-12-03T02:04:00Z", 24, 25, 1.0)],
                  [{"event": "start", "mode": "live"}])
    sess = cp.all_sessions(p)
    assert [round(s["total"], 2) for s in sess] == [-0.5, 1.0]
    assert sess[0]["rewards_kind"] == "earned" and sess[0]["fills"] == 1
    assert sess[0]["secs"] == 0          # rows an hour apart: a gap, not run time
    t = cp.ResultsTab.totals(sess)
    assert round(t["total"], 2) == 0.5 and (t["won"], t["lost"]) == (1, 1)
    assert t["secs"] == 240


def test_live_session_baseline_without_positions_is_corrected(tmp_path):
    d = str(tmp_path / "s")
    # v1.19: the baseline was the $9.73 cash only; the shares (worth $15.25) then sold into cash
    write_session(d, [("2026-12-03T00:00:00Z", 9.73, 9.73, 0), ("2026-12-03T00:03:00Z", 21.16, 21.16, 11.43)],
                  [{"event": "start", "mode": "live"},
                   {"event": "bankroll_set", "cash": 9.73, "positions": 15.25}])
    sm = cp.session_summary(d)
    assert sm["start_equity"] == pytest.approx(24.98) and sm["pnl"] == pytest.approx(-3.82)


def test_session_after_one_that_held_shares_starts_from_its_end(tmp_path):
    p = cp.BotProfile("live", "Live", str(tmp_path / "live"))
    write_session(os.path.join(p.archive, "2026-12-03_023618"),
                  [("2026-12-03T04:18:34Z", 24.98, 24.98, 0), ("2026-12-03T05:35:16Z", 9.73, 23.48, -1.5)],
                  [{"event": "start", "mode": "live"}])
    write_session(p.state_dir,
                  [("2026-12-03T05:36:35Z", 9.73, 9.73, 0), ("2026-12-03T05:49:46Z", 21.16, 21.16, 11.43)],
                  [{"event": "start", "mode": "live"}])
    sess = cp.all_sessions(p)
    assert sess[1]["start_equity"] == pytest.approx(23.48) and sess[1]["pnl"] == pytest.approx(-2.32)
    assert sum(x["pnl"] for x in sess) == pytest.approx(21.16 - 24.98)


def test_results_show_only_the_live_bot():
    import inspect
    assert "for prof in PROFILES:" in inspect.getsource(cp.ResultsTab.refresh)


def test_roi_per_day_and_month():
    day, month, base, profit = cp.roi_rates(0.5, 25.5, 0.5, 12 * 3600, 100)
    assert base == 25.0 and day == pytest.approx(0.04) and month == pytest.approx(1.2)
    assert cp.roi_rates(0.5, 25.5, 0.5, 60, 100) is None             # under 3 minutes
    assert cp.roi_rates(None, None, None, 3600, 25) is None
    assert cp.roi_rates(-1.0, None, None, 86400, 25)[0] == pytest.approx(-0.04)   # bankroll fallback


def test_fills_tab_keeps_only_buys_still_held():
    f = lambda ep, side, size, mk="m", tok="YES", px=0.1: {"_epoch": ep, "market": mk, "token": tok,
                                                          "side": side, "size": size, "price": px}
    fills = [f(1, "BUY", 20), f(2, "SELL", 20, px=0.11),        # closed
             f(3, "BUY", 20), f(4, "BUY", 10), f(5, "SELL", 25),  # 5 left of the second buy
             f(6, "BUY", 20, mk="x")]
    rows = cp.open_buy_fills(fills)
    assert [(r[0]["_epoch"], r[1]) for r in rows] == [(6, 20.0), (4, 5.0)]
    # the wallet no longer holds x (sold by hand): it drops out; m shows its price now
    rows = cp.open_buy_fills(fills, [{"slug": "m", "token": "YES", "now_price": 0.08}])
    assert [(r[0]["_epoch"], r[1], r[2]) for r in rows] == [(4, 5.0, 0.08)]


def test_order_cost_is_shares_times_price():
    assert cp.orders_cost(["BUY YES 20@0.24", "SELL NO 100@0.125"]) == pytest.approx(4.8 + 12.5)
    assert cp.orders_cost(["junk"]) == 0


def test_panel_sends_settings_to_a_running_bot(tmp_path):
    import types
    p = cp.BotProfile("live", "Live", str(tmp_path / "live"), sizable=True,
                      modes=["Live (REAL MONEY)"])
    var = lambda v: types.SimpleNamespace(get=lambda: v)
    fake = types.SimpleNamespace(
        mode="running", p=p, push_after=None, pushed_duration="Until I press Stop",
        bank_var=var("Whole balance"), stop_var=var("$3"), pstop_var=var("off"),
        duration=var("6 hours"), mode_var=var("Live (REAL MONEY)"), markets_var=var("5"), hedge_var=var("1 min"),
        back_var=var("1 tick"))
    fake.parse_choice = lambda: cp.Panel.parse_choice(fake)
    fake.parse_markets = lambda: cp.Panel.parse_markets(fake)
    fake.choice_error = lambda short=None: cp.Panel.choice_error(fake, short)
    fake.save_choice = lambda: None
    cp.Panel.push_settings(fake)
    with open(os.path.join(p.state_dir, "live_settings.json")) as f:
        sent = json.load(f)
    assert sent["bankroll"] == "all" and sent["stop_loss"] == "$3" and sent["position_stop"] == ""
    assert sent["run_for_s"] == 6 * 3600 and sent["max_markets"] == 5 and sent["hedge_after_min"] == 1
    assert sent["back_ticks"] == 1


def test_open_pnl_falls_back_to_the_buy_fill_price():
    import control_panel as cp
    q = {"market": "pedro", "mid": 0.125, "pos_yes": 20.0, "pos_no": 0.0}   # older bot: no yes_entry
    assert cp.open_pnl_text(q) == "?"
    value, pnl, n, unknown = cp.open_pnl(q, {"YES": 0.13})
    assert (round(value, 2), round(pnl, 2), n, unknown) == (2.5, -0.1, 1, 0)
    assert cp.open_pnl_text(q, {"YES": 0.13}) == cp.money(-0.1, True)
    assert cp.open_pnl(dict(q, yes_entry=0.10))[1] > 0          # the bot's own average wins


def test_market_links():
    import control_panel as cp
    assert cp.slug_of_iid("m:pedro-sanchez") == "pedro-sanchez"
    assert cp.slug_of_iid("s3|bitcoin-puzzle") == "bitcoin-puzzle"
    assert cp.slug_of_iid("e7|") == "" and cp.slug_of_iid("I001") == ""
    assert cp.market_url("bitcoin-puzzle") == "https://polymarket.com/market/bitcoin-puzzle"


def test_sell_only_markets_are_not_counted_as_quoting():
    import control_panel as cp
    assert cp.selling_only({"pos_yes": 20, "quotes": ["SELL YES 20@0.14"]})
    assert not cp.selling_only({"pos_yes": 0, "quotes": ["BUY YES 20@0.12"]})
    assert not cp.selling_only({"pos_yes": 20, "quotes": ["SELL YES 20@0.14", "BUY NO 20@0.85"]})
    assert not cp.selling_only({"pos_yes": 0, "quotes": []})


def test_lifetime_rewards_count_each_day_once():
    ev = [{"event": "rewards", "date": "2026-12-03", "data": [{"earnings": 1.0}], "_epoch": 1},
          {"event": "rewards", "date": "2026-12-03", "data": [{"earnings": 2.1}], "_epoch": 5},
          {"event": "rewards", "date": "2026-12-02", "data": [{"earnings": 0.5}], "_epoch": 3}]
    assert cp.lifetime_paid(ev) == {"2026-12-03": 2.1, "2026-12-02": 0.5}
    t = cp.ResultsTab.totals([
        {"secs": 60, "pnl": -1, "rewards": 2.1, "total": 1.1, "fills": 0, "buys": 0, "start_equity": 25,
         "start": 0, "paid_days": {"2026-12-03": 2.1}},
        {"secs": 60, "pnl": -1, "rewards": 2.5, "total": 1.5, "fills": 0, "buys": 0, "start_equity": 25,
         "start": 1, "paid_days": {"2026-12-03": 2.5}}])
    assert t["rewards"] == 2.5 and t["total"] == 0.5          # not 2.1 + 2.5


def test_wallet_trading_pnl_counts_closed_and_open():
    h = {"closed": [{"pnl": -4.6}, {"pnl": -0.2}],
         "open": [{"slug": "m", "token": "NO", "size": 10, "buy": 0.5, "now_price": None}]}
    markets = {"m": {"quote": {"mid": 0.6}}}                  # NO at 0.4
    assert cp.hist_trading(h, markets) == pytest.approx(-4.8 - 1.0)
    assert cp.hist_trading(h, {}) is None


def test_rules_become_the_bots_settings(tmp_path):
    env = cp.rules_env(cp.rule_defaults())
    assert env["MIN_DAY_ROI"] == "0.25" and env["MAX_VOLUME_24H"] == "5000"
    assert env["MIN_VOLUME_24H"] == "0"                     # off by default
    assert env["JUMP_THRESHOLD"] == "0.03" and env["MAX_MARKET_SHARE"] == "0.4"
    assert env["BLOCK_EVENTS"] == "true" and env["EVENT_TERMS"] == ""   # built-in list
    r = cp.rule_defaults()
    r["MAX_VOLUME_24H"]["on"] = False
    r["MIN_DAY_ROI"]["value"] = "30%"
    r["EVENT_TERMS"]["value"] = "cs2\nvalorant"
    assert cp.check_rules(r) is None
    env = cp.rules_env(r)
    assert env["MAX_VOLUME_24H"] == "0" and env["MIN_DAY_ROI"] == "0.3"
    assert env["EVENT_TERMS"] == "cs2;;valorant"
    r["MIN_DAY_ROI"]["value"] = "lots"
    assert "number" in cp.check_rules(r)
    # saved choices reach the live bot's environment
    p = cp.BotProfile("live", "Live", str(tmp_path), settings={"FAST_CHECK_S": "0.5"}, sizable=True)
    import json as _j
    saved = cp.rule_defaults()
    saved["HEDGE_COOLDOWN_MIN"]["value"] = 45
    (tmp_path / "rules.json").write_text(_j.dumps(saved))
    assert p.settings()["HEDGE_COOLDOWN_MIN"] == "45"


def test_min_buy_price_rule_is_off_by_default():
    import control_panel as cp
    env = cp.rules_env(cp.rule_defaults())
    assert env["MIN_BUY_PRICE"] == "0" and env["MAX_BUY_PRICE"] == "0.9"
    rules = cp.rule_defaults()
    rules["MIN_BUY_PRICE"] = {"on": True, "value": 0.2}
    assert cp.rules_env(rules)["MIN_BUY_PRICE"] == "0.2"


def test_session_paid_counts_rewards_from_the_reset_on():
    import control_panel as cp
    ep = lambda s: cp.to_epoch(s)

    def r(ts, date, v):
        return {"event": "rewards", "date": date, "_epoch": ep(ts), "data": [{"earnings": v}]}
    ev = [r("2026-12-02T23:00:00Z", "2026-12-02", 1.5),
          r("2026-12-03T20:00:00Z", "2026-12-03", 3.0),     # before the reset at 21:00
          r("2026-12-03T21:05:00Z", "2026-12-02", 1.5),
          r("2026-12-03T21:05:00Z", "2026-12-03", 3.1),
          r("2026-12-03T23:00:00Z", "2026-12-03", 3.6),
          r("2026-12-04T01:00:00Z", "2026-12-04", 0.4)]
    out = cp.session_paid(ev, ep("2026-12-03T21:00:00Z"))
    assert out == {"2026-12-03": pytest.approx(0.6), "2026-12-04": pytest.approx(0.4)}
    assert cp.session_paid(ev, None) == {}
    # No reading before the reset: the session's first reading of that day is the baseline.
    assert cp.session_paid(ev[3:], ep("2026-12-03T21:00:00Z"))["2026-12-03"] == pytest.approx(0.5)


def test_hist_trading_since_counts_only_trades_closed_this_session():
    import control_panel as cp
    h = {"closed": [{"pnl": -4.0, "closed": 100}, {"pnl": 1.0, "closed": 200}],
         "open": [{"slug": "a", "token": "YES", "size": 10, "buy": 0.5, "now_price": 0.4}]}
    assert cp.hist_trading(h, since=150) == pytest.approx(1.0 - 1.0)
    assert cp.hist_trading(h, since=float("inf")) == pytest.approx(-1.0)
    assert cp.hist_trading(h) == pytest.approx(-4.0)


def test_rewards_split_over_the_sessions_of_a_day_and_payouts_shared():
    base = {"fills": 0, "buys": 0, "start": 0}
    sess = [{"pnl": 0.0, "secs": 600, "start_equity": 12.0, "paid_days": {"2026-12-03": 3.0}},
            {"pnl": 0.0, "secs": 600, "start_equity": 12.0, "paid_days": {"2026-12-03": 3.6}},
            {"pnl": -1.0, "secs": 600, "start_equity": 12.0, "paid_days": {"2026-12-03": 3.6, "2026-12-04": 0.2}}]
    for s in sess:
        s.update(base)
    cp.split_rewards(sess)
    assert [round(s["rewards"], 2) for s in sess] == [3.0, 0.6, 0.2]     # not 3.0 / 3.6 / 3.8
    assert sess[2]["total"] == pytest.approx(-0.8)
    paid = cp.to_epoch("2026-12-04T00:00:12Z")
    left = cp.split_received(sess, [(paid, 3.6)])
    assert left == 0 and [round(s["received"], 2) for s in sess] == [3.0, 0.6, 0.0]
    assert cp.ResultsTab.totals(sess)["rewards"] == pytest.approx(3.8)


def test_rewards_received_reads_reward_rows_of_the_activity():
    act = [{"type": "TRADE", "usdc_size": 2.0, "timestamp": 5},
           {"type": "REWARD", "usdc_size": 3.8449, "timestamp": 1796342412}]
    assert cp.rewards_received(act) == [(1796342412.0, 3.8449)]


def test_quote_value_counts_buy_orders_and_held_shares():
    q = {"quotes": ["BUY YES 43@0.11", "SELL NO 20@0.9"], "mid": 0.115, "pos_yes": 0, "pos_no": 20}
    assert cp.quote_value(q) == pytest.approx(43 * 0.11 + 20 * 0.885)


def test_payout_during_a_session_is_not_trading_profit():
    s = [{"start": 100.0, "end": 200.0, "pnl": 3.84, "rewards": 0.07, "start_equity": 12.83, "secs": 600}]
    cp.exclude_payouts(s, [(150.0, 3.84), (500.0, 1.0)])
    assert s[0]["pnl"] == pytest.approx(0.0) and s[0]["total"] == pytest.approx(0.07)


def test_exit_depth_rule_is_off_by_default():
    env = cp.rules_env(cp.rule_defaults())
    assert env["EXIT_DEPTH_MULT"] == "0"
    rules = cp.rule_defaults()
    rules["EXIT_DEPTH_MULT"] = {"on": True, "value": 10}
    assert cp.rules_env(rules)["EXIT_DEPTH_MULT"] == "10"
