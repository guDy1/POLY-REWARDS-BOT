"""v1.47: pick markets by rewards minus expected fill loss, extra fill/queue logging, Fills tab price."""
import time
import types

import pytest

from rewards_bot import config as config_mod, scanner, polymarket as pm
from rewards_bot.strategy import Book, level_sizes
from test_scanner import market


def trade(token, side, size):
    return {"token_id": token, "side": side, "size": size, "timestamp": time.time() - 60}


def test_taker_sells_count_hits_on_each_token():
    trades = [trade("Y", "SELL", 10),      # sold Yes: hits a Yes bid
              trade("N", "BUY", 30),       # bought No: matches a Yes bid too
              trade("N", "SELL", 6),       # sold No: hits a No bid
              trade("Y", "BUY", 50),       # bought Yes: hits a No bid
              trade("Y", "SELL", 4)]       # under 5 shares: not counted
    assert scanner.taker_sells(trades, "Y") == {"YES": 2, "NO": 2}


def test_expected_loss_uses_our_buy_size_and_token():
    r = {"buys": [["YES", 0.13, 20]]}
    loss = scanner.expected_loss(r, {"YES": 10.0, "NO": 99.0}, 0.25, 0.03)
    assert loss == pytest.approx(10 * 0.25 * 20 * 0.03)      # $1.50/day, the No sells don't count


def test_sells_per_day_scales_to_the_window_and_caches(monkeypatch):
    scanner._LOSS_CACHE.clear()
    calls = []

    def fake(cid, since, max_pages=10):
        calls.append(cid)
        return [trade("Y", "SELL", 10)] * 6
    monkeypatch.setattr(pm, "recent_trades", fake)
    out = scanner.sells_per_day("c1", "Y", age_h=None, now=1_000_000)
    assert out["YES"] == pytest.approx((6 + 10) / (72 + 24) * 24)    # 6 sells in 72 h + the v1.48 prior
    young = scanner.sells_per_day("c2", "Y", age_h=12, now=1_000_000)
    assert young["YES"] == pytest.approx((6 + 10) / (12 + 24) * 24)  # 6 sells in a 12 h old market
    assert (out["hours"], young["hours"]) == (72, 12)
    again = scanner.sells_per_day("c1", "Y", age_h=None, now=1_000_100)
    assert calls == ["c1", "c2", "c1"]                      # v1.55: every scan reads what is new...
    assert again["YES"] == out["YES"]                        # ...and the same trades aren't counted twice


def scan_cfg(**kw):
    c = config_mod.Config(min_daily_rate=10, max_market_usd=6, bankroll=25, reserve=1, max_markets=4,
                          scan_min_days_to_end=3, scan_max_day_move=0.10, min_book_depth=0, min_day_roi=0,
                          max_swing_1h=0, max_volume_24h=0)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def setup_scan(monkeypatch, sells):
    scanner._LOSS_CACHE.clear()
    a = market(condition_id="a", market_slug="busy", rewards_min_size=10, rewards_config=[{"rate_per_day": 100}],
               tokens=[{"token_id": "ya", "outcome": "Yes", "price": 0.4}, {"token_id": "na", "outcome": "No", "price": 0.6}])
    b = market(condition_id="b", market_slug="quiet", rewards_min_size=10, rewards_config=[{"rate_per_day": 60}],
               tokens=[{"token_id": "yb", "outcome": "Yes", "price": 0.4}, {"token_id": "nb", "outcome": "No", "price": 0.6}])
    monkeypatch.setattr(pm, "rewards_markets", lambda pages, min_rate=None: [a, b])
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "100"}],
                                                     "asks": [{"price": "0.41", "size": "100"}]})
    monkeypatch.setattr(scanner, "_end", lambda m: None)
    rates = {"a": 100.0, "b": 60.0}
    monkeypatch.setattr(pm, "market_info", lambda cid: pm.MarketInfo(
        cid, cid, "q", "Y", "N", 0.01, 5, 10, 3, rates[cid], True, None))
    yes = {"a": "ya", "b": "yb"}
    monkeypatch.setattr(pm, "recent_trades", lambda cid, since, max_pages=10:
                        [trade(yes[cid], "SELL", 10)] * sells[cid])


def test_scan_ranks_by_score_and_skips_when_losses_beat_rewards(monkeypatch):
    setup_scan(monkeypatch, {"a": 1500, "b": 0})
    out = scanner.scan(scan_cfg())
    rows = {r["slug"]: r for r in out["candidates"]}
    assert rows["busy"]["est_day"] > rows["quiet"]["est_day"]          # the busy one pays more...
    assert rows["busy"]["score_day"] < 0 < rows["quiet"]["score_day"]  # ...but its fills cost more
    assert "fill losses > rewards" in rows["busy"]["skip"]
    assert out["picks"] == ["b"]
    assert out["candidates"][0]["slug"] == "quiet"                     # ranked by score
    assert rows["quiet"]["sells_day"] == 2.5 and rows["busy"]["exp_loss_day"] > 0   # quiet: just the prior (v1.48)


def test_scan_without_the_rule_ranks_by_est(monkeypatch):
    setup_scan(monkeypatch, {"a": 1500, "b": 0})
    out = scanner.scan(scan_cfg(score_by_loss=False))
    assert out["candidates"][0]["slug"] == "busy" and "score_day" not in out["candidates"][0]
    assert set(out["picks"]) == {"a", "b"}


def test_config_reads_the_new_rules(monkeypatch, tmp_path):
    (tmp_path / "markets.json").write_text('{"markets": []}')
    monkeypatch.setenv("SCORE_BY_LOSS", "false")
    monkeypatch.setenv("FILL_RATIO", "0.4")
    monkeypatch.setenv("LOSS_PER_SHARE", "0.02")
    c = config_mod.load(str(tmp_path / "markets.json"))
    assert (c.score_by_loss, c.fill_ratio, c.loss_per_share) == (False, 0.4, 0.02)


def test_level_sizes_for_both_tokens():
    book = Book(bids=[(0.13, 100), (0.12, 50), (0.10, 7)], asks=[(0.15, 40), (0.16, 60)])
    assert level_sizes(book, "YES", 0.13, 0.01) == [100, 50, 0, 7]
    # a No bid at 0.85 is a Yes ask at 0.15; 0.84 -> 0.16
    assert level_sizes(book, "NO", 0.85, 0.01, n=2) == [40, 60]


def test_maker_fill_carries_the_taker_order():
    from test_stream import feed
    creds = types.SimpleNamespace(api_key="me", api_secret="s", api_passphrase="p")
    f = feed(creds)
    f.handle("user", {"event_type": "trade", "status": "MATCHED", "market": "isr", "asset_id": "N1",
                      "side": "SELL", "size": "352", "price": "0.16", "taker_order_id": "t1",
                      "trader_side": "MAKER",
                      "maker_orders": [{"order_id": "o1", "owner": "me", "asset_id": "N1",
                                        "matched_amount": "42", "price": "0.16", "side": "BUY"}]})
    (x,) = f.pop_fills()
    assert x["size"] == 42 and x["taker_size"] == 352 and x["taker_price"] == 0.16


def test_markouts_are_logged_when_due():
    from rewards_bot.bot import Bot
    logged = []
    b = Bot.__new__(Bot)
    b.log = types.SimpleNamespace(event=lambda ev, **kw: logged.append((ev, kw)))
    b.feed = types.SimpleNamespace(top=lambda tok: (0.12, 0.15))
    info = types.SimpleNamespace(slug="m", yes_token="Y")
    b.markouts = [(100, "Y", info, "YES", 0.13, 1), (110, "N", info, "NO", 0.87, 10)]
    b.log_markouts(now=105)
    assert logged == [("fill_markout", {"market": "m", "token": "YES", "price": 0.13, "after_s": 1,
                                        "bid": 0.12, "ask": 0.15})]
    b.log_markouts(now=111)
    assert logged[-1][1]["bid"] == 0.85 and logged[-1][1]["ask"] == 0.88 and b.markouts == []


def test_panel_rules_and_fills_price_column():
    cp = pytest.importorskip("control_panel")
    env = cp.rules_env(cp.rule_defaults())
    assert env["SCORE_BY_LOSS"] == "true" and env["FILL_RATIO"] == "0.25" and env["LOSS_PER_SHARE"] == "0.03"
    import inspect
    src = inspect.getsource(cp)
    assert '("nowpx", "Price now"' in src            # not "now": an old saved 883 px width hid it
