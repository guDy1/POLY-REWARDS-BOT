"""v1.52: pump pause 30%, scanner reads every page down to MIN_DAILY_RATE, 1-minute background rescans
with sticky picks, faster intervals."""
import time

from rewards_bot import bot as bot_mod, config as config_mod, polymarket as pm, scanner
from test_scanner import market


def test_defaults():
    c = config_mod.Config()
    assert (c.pump_pct, c.scan_every_min, c.loop_s, c.balance_every_s, c.stream_requote_s, c.scan_pages) == \
        (0.30, 1.0, 5.0, 60.0, 1.0, 20)
    assert scanner.LOSS_CACHE_S == 300 and bot_mod.INFO_EVERY_S == 60


def test_rewards_pages_stop_under_the_pool_floor(monkeypatch):
    pages = [[{"rewards_config": [{"rate_per_day": r}]} for r in rs] for rs in ([50, 30], [20, 12], [9, 5], [4])]
    calls = []

    def get(url, p):
        i = len(calls)
        calls.append(p)
        return {"data": pages[i], "next_cursor": "c%d" % (i + 1)}
    monkeypatch.setattr(pm, "_get", get)
    out = pm.rewards_markets(pages=20, min_rate=10)
    assert len(calls) == 3 and len(out) == 6                    # stops after the page that ends under $10
    calls.clear()
    assert len(pm.rewards_markets(pages=2)) == 4                # no floor: the page count is the limit


def setup(monkeypatch, mkts, rates):
    monkeypatch.setattr(pm, "rewards_markets", lambda pages, min_rate=None: mkts)
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "1000"}],
                                                     "asks": [{"price": "0.41", "size": "1000"}]})
    monkeypatch.setattr(scanner, "_end", lambda m: None)
    monkeypatch.setattr(scanner, "sells_per_day", lambda *a, **k: {"YES": 0.0, "NO": 0.0, "hours": 72})
    monkeypatch.setattr(pm, "market_info", lambda cid: pm.MarketInfo(
        cid, cid, "q", "Y", "N", 0.01, 5, 10, 3, rates[cid], True, None))


def cfg():
    return config_mod.Config(min_daily_rate=10, max_market_usd=6, bankroll=25, reserve=1, max_markets=1,
                             scan_min_days_to_end=3, scan_max_day_move=0.10, min_book_depth=0,
                             min_day_roi=0, min_age_h=0, max_volume_24h=0)


def test_a_quoted_market_is_kept_unless_beaten_by_25pct(monkeypatch):
    a = market(condition_id="a", market_slug="a", rewards_min_size=10, rewards_config=[{"rate_per_day": 100}])
    b = market(condition_id="b", market_slug="b", rewards_min_size=10, rewards_config=[{"rate_per_day": 110}])
    setup(monkeypatch, [a, b], {"a": 100.0, "b": 110.0})
    assert scanner.scan(cfg())["picks"] == ["b"]                 # fresh: the better one
    assert scanner.scan(cfg(), quoting={"a"})["picks"] == ["a"]     # quoted now, b only ~10% better: kept
    b["rewards_config"] = [{"rate_per_day": 200}]
    setup(monkeypatch, [a, b], {"a": 100.0, "b": 200.0})
    assert scanner.scan(cfg(), quoting={"a"})["picks"] == ["b"]     # 2x better: replaced


def test_a_quoted_market_that_fails_a_filter_is_dropped(monkeypatch):
    a = market(condition_id="a", market_slug="a", rewards_min_size=10)
    b = market(condition_id="b", market_slug="b", rewards_min_size=10)
    setup(monkeypatch, [a, b], {"a": 100.0, "b": 100.0})
    c = cfg()
    c.min_day_roi = 0.30
    monkeypatch.setattr(scanner, "thin", lambda r, cfg: "1d ROI 13% under 30%" if r["condition_id"] == "a" else None)
    assert scanner.scan(c, quoting={"a"})["picks"] == ["b"]


def test_scan_runs_in_the_background_and_is_applied_on_the_main_thread(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=True, state_dir=tmp_path))
    b.picks = ["old"]
    started = []

    def slow(self):
        started.append(time.time())
        time.sleep(0.3)
        return {"picks": ["new"], "budgets": {"new": 5.0}, "slot_fills": []}
    monkeypatch.setattr(bot_mod.Bot, "scan_now", slow)
    monkeypatch.setattr(bot_mod.Bot, "active_ids", lambda self: [])
    t0 = time.time()
    b.refresh_infos()
    assert time.time() - t0 < 0.2 and b.picks == ["old"]        # didn't wait for the scan
    b.scan_thread.join()
    b.refresh_infos()
    assert b.picks == ["new"] and b.budgets == {"new": 5.0}
