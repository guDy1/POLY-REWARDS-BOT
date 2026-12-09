"""v1.50: when fewer than MAX_MARKETS pass, markets whose minimum order is over MAX_MARKET_USD but fits
40% of the bank (and what is left) can fill the empty slots; the bot sizes them to their budget."""
from rewards_bot import config as config_mod, polymarket as pm, scanner
from test_scanner import market


def setup(monkeypatch, mkts):
    monkeypatch.setattr(pm, "rewards_markets", lambda pages: mkts)
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "1000"}],
                                                     "asks": [{"price": "0.41", "size": "1000"}]})
    monkeypatch.setattr(scanner, "_end", lambda m: None)
    monkeypatch.setattr(scanner, "sells_per_day", lambda *a, **k: {"YES": 0.0, "NO": 0.0, "hours": 72})
    monkeypatch.setattr(pm, "market_info", lambda cid: pm.MarketInfo(
        cid, cid, "q", "Y", "N", 0.01, 5, 10, 3, 100.0, True, None))


def cfg(markets=4):
    return config_mod.Config(min_daily_rate=10, max_market_usd=6, bankroll=25, reserve=1, max_markets=markets,
                             scan_min_days_to_end=3, scan_max_day_move=0.10, min_book_depth=0,
                             min_day_roi=0, min_age_h=0, max_volume_24h=0)


def test_empty_slot_takes_a_bigger_minimum_market(monkeypatch):
    fit = market(condition_id="f", market_slug="fits", rewards_min_size=10)        # $4
    mid = market(condition_id="m", market_slug="eight", rewards_min_size=20)       # $8: <= 40% of $24
    huge = market(condition_id="h", market_slug="huge", rewards_min_size=30)       # $12: > $9.60
    setup(monkeypatch, [fit, mid, huge])
    out = scanner.scan(cfg())
    assert set(out["picks"]) == {"f", "m"} and out["slot_fills"] == ["m"]
    tb = {r["slug"]: r for r in out["too_big"]}
    assert tb["eight"]["picked"] and "skip" not in tb["eight"]
    assert "per market" in tb["huge"]["skip"] and not tb["huge"].get("picked")
    assert out["budgets"]["m"] <= 0.4 * 24 + 0.01


def test_no_slot_fill_when_the_slots_are_full(monkeypatch):
    a = market(condition_id="a", market_slug="a", rewards_min_size=10)
    b = market(condition_id="b", market_slug="b", rewards_min_size=10)
    mid = market(condition_id="m", market_slug="eight", rewards_min_size=20)
    setup(monkeypatch, [a, b, mid])
    out = scanner.scan(cfg(markets=2))
    assert set(out["picks"]) == {"a", "b"} and out["slot_fills"] == []
    assert "per market" in {r["slug"]: r for r in out["too_big"]}["eight"]["skip"]


def test_bot_sizes_a_slot_fill_to_its_budget_without_size_by_pool(tmp_path):
    from rewards_bot import bot as bot_mod
    c = config_mod.Config(dry_run=True, auto_markets=True, state_dir=tmp_path, bankroll=25, reserve=1,
                          max_market_usd=6, size_by_pool=False)
    b = bot_mod.Bot(c)
    b.slot_fills, b.budgets = {"m"}, {"m": 8.5, "x": 7.0}
    assert b.market_cap("m") == 8.5 and b.market_cap("x") == 6
    b.budgets["m"] = 20.0
    assert b.market_cap("m") == 9.6                                # never over 40% of the bank
