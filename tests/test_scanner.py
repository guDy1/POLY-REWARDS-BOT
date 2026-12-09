import pytest
import datetime as dt

from rewards_bot import config as config_mod
from rewards_bot.scanner import prefilter

NOW = dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc)


def cfg():
    return config_mod.Config(min_daily_rate=10, max_market_usd=50, scan_min_days_to_end=3,
                             scan_max_day_move=0.10)


def market(**kw):
    m = {"question": "Will the Senate pass the bill by March 31?", "market_slug": "senate-bill",
         "event_slug": "senate", "rewards_config": [{"rate_per_day": 100}], "rewards_min_size": 50,
         "rewards_max_spread": 3, "one_day_price_change": 0.01, "end_date": "2027-03-31 00:00:00+00",
         "tokens": [{"token_id": "1", "outcome": "Yes", "price": 0.4},
                    {"token_id": "2", "outcome": "No", "price": 0.6}]}
    m.update(kw)
    return m


def test_keeps_a_normal_market():
    assert prefilter(market(), cfg(), NOW) is None


def test_drops_small_pool():
    assert prefilter(market(rewards_config=[{"rate_per_day": 5}]), cfg(), NOW) == "pool too small"


def test_drops_weather_and_sports():
    assert prefilter(market(question="Highest temperature in Paris on December 3?"), cfg(), NOW)
    assert prefilter(market(question="Lakers vs. Celtics"), cfg(), NOW)
    assert prefilter(market(market_slug="bitcoin-up-or-down-december-2"), cfg(), NOW)


def test_drops_too_big_minimum_and_extreme_prices():
    assert prefilter(market(rewards_min_size=200), cfg(), NOW) == "minimum size too big for our budget"
    tokens = [{"token_id": "1", "outcome": "Yes", "price": 0.98},
              {"token_id": "2", "outcome": "No", "price": 0.02}]
    assert prefilter(market(tokens=tokens), cfg(), NOW) == "price near 0 or 1"


def test_drops_ending_soon_and_volatile():
    assert prefilter(market(end_date="2026-12-03 12:00:00+00"), cfg(), NOW) == "ends too soon"
    assert prefilter(market(one_day_price_change=-0.2), cfg(), NOW) == "moved too much in the last day"


def test_stale_end_date_is_not_a_reason_to_drop():
    assert prefilter(market(end_date="2026-10-28 03:59:00+00"), cfg(), NOW) is None


def test_drops_one_day_event_markets():
    assert prefilter(market(question="Will Donald Trump publicly insult someone on December 7, 2026?",
                            market_slug="will-donald-trump-publicly-insult-someone-on-december-7-2026"),
                     cfg(), NOW)
    assert prefilter(market(question="Next Israeli government formed by December 15?"), cfg(), NOW) is None


def _scan_cfg():
    return config_mod.Config(min_daily_rate=10, max_market_usd=50, scan_max_spread=0.03, scan_max_share=0.5)


def _book(bids, asks):
    return {"bids": [{"price": str(p), "size": str(s)} for p, s in bids],
            "asks": [{"price": str(p), "size": str(s)} for p, s in asks]}


def test_evaluate_skips_wide_books(monkeypatch):
    from rewards_bot import scanner
    monkeypatch.setattr(scanner.pm, "order_book", lambda t: _book([(0.40, 500)], [(0.45, 500)]))
    assert scanner.evaluate(market(), _scan_cfg()) is None          # 5c spread


def test_evaluate_caps_the_share(monkeypatch):
    from rewards_bot import scanner
    # tight book where nobody else meets the minimum size: raw estimate would be 100% of the pool
    monkeypatch.setattr(scanner.pm, "order_book", lambda t: _book([(0.40, 10)], [(0.42, 10)]))
    r = scanner.evaluate(market(condition_id="0xabc"), _scan_cfg())
    assert r is not None and r["share"] == 0.5 and r["est_day"] == 50.0


def test_small_budget_keeps_markets_whose_cheap_side_fits():
    small = config_mod.Config(min_daily_rate=10, max_market_usd=6, scan_min_days_to_end=3,
                              scan_max_day_move=0.10)
    # 20 shares of the 0.25 side cost $5: one side fits in $6
    m = market(rewards_min_size=20, tokens=[{"token_id": "1", "outcome": "Yes", "price": 0.25},
                                            {"token_id": "2", "outcome": "No", "price": 0.75}])
    assert prefilter(m, small, NOW) is None
    # at 0.5 both sides cost $10
    m = market(rewards_min_size=20, tokens=[{"token_id": "1", "outcome": "Yes", "price": 0.5},
                                            {"token_id": "2", "outcome": "No", "price": 0.5}])
    assert prefilter(m, small, NOW) == "minimum size too big for our budget"


def test_scan_lists_good_pools_whose_minimum_does_not_fit(monkeypatch):
    from rewards_bot import scanner, polymarket as pm
    c = config_mod.Config(min_daily_rate=10, max_market_usd=6, bankroll=25, reserve=1, max_markets=4,
                          scan_min_days_to_end=3, scan_max_day_move=0.10, min_book_depth=0)
    small = market(condition_id="s", market_slug="small", rewards_min_size=20)    # 20 x 0.40 = $8 > $6
    big = market(condition_id="b", market_slug="big", rewards_min_size=200,
                 rewards_config=[{"rate_per_day": 500}])                            # $80: more than all
    monkeypatch.setattr(pm, "rewards_markets", lambda pages, min_rate=None: [small, big])
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "100"}],
                                                     "asks": [{"price": "0.41", "size": "100"}]})
    monkeypatch.setattr(scanner, "_end", lambda m: None)
    monkeypatch.setattr(pm, "market_info", lambda cid: (_ for _ in ()).throw(RuntimeError("offline")))
    monkeypatch.setattr(scanner, "sells_per_day", lambda *a, **k: {"YES": 0.0, "NO": 0.0, "hours": 72})
    out = scanner.scan(c)
    assert [r["slug"] for r in out["too_big"]] == ["small"]       # $80 doesn't fit even one market
    r = out["too_big"][0]
    assert r["min_cost"] == 8.0 and r["too_big"] and r["skip"] == "couldn't load details"
    assert out["picks"] == [] and out["per_market"] == 6


def test_day_roi_text():
    import pytest
    cp = pytest.importorskip("control_panel")
    assert cp.day_roi_text(1.2, 2.4) == "50%"
    assert cp.day_roi_text(None, 2.4) == "-" and cp.day_roi_text(1.0, 0) == "-"


def test_scan_rechecks_the_pool_on_the_market_page_and_skips_excluded(monkeypatch):
    from rewards_bot import scanner, polymarket as pm
    c = config_mod.Config(min_daily_rate=10, max_market_usd=6, bankroll=25, reserve=1, max_markets=4,
                          scan_min_days_to_end=3, scan_max_day_move=0.10, min_book_depth=0)
    a = market(condition_id="a", market_slug="cut", rewards_min_size=10,
               rewards_config=[{"rate_per_day": 40}])        # the list says $40, the page says $5
    b = market(condition_id="b", market_slug="ok", rewards_min_size=10)
    x = market(condition_id="x", market_slug="excluded", rewards_min_size=10)
    monkeypatch.setattr(pm, "rewards_markets", lambda pages, min_rate=None: [a, b, x])
    monkeypatch.setattr(pm, "order_book", lambda t: {"bids": [{"price": "0.39", "size": "100"}],
                                                     "asks": [{"price": "0.41", "size": "100"}]})
    monkeypatch.setattr(scanner, "_end", lambda m: None)
    rates = {"a": 5.0, "b": 100.0, "x": 100.0}
    monkeypatch.setattr(pm, "market_info", lambda cid: pm.MarketInfo(
        cid, cid, "q", "Y", "N", 0.01, 5, 10, 3, rates[cid], True, None))
    out = scanner.scan(c, exclude={"x"})
    assert out["picks"] == ["b"]
    skips = {r["slug"]: r.get("skip") for r in out["candidates"]}
    assert skips["cut"] == "pool now $5/day" and "skipped by the bot" in skips["excluded"]


def test_money_goes_where_it_earns_most_per_dollar():
    from rewards_bot.scanner import allocate
    picks = [{"condition_id": "cirg", "cost": 2.4, "est_day": 4.85},     # 2.02 $/day per $
             {"condition_id": "goog", "cost": 2.2, "est_day": 3.98},     # 1.81
             {"condition_id": "bip", "cost": 2.2, "est_day": 1.68}]      # 0.76
    b = allocate(picks, 12.0, cap_share=1.0)       # 5.2 left after the minimums
    assert b["cirg"] > b["goog"] > b["bip"] and abs(sum(b.values()) - 12.0) < 0.02
    assert abs((b["cirg"] - 2.4) / (b["bip"] - 2.2) - 2.02 / 0.76) < 0.05
    capped = allocate(picks, 30.0)                 # no market above 40% (12): the rest moves on
    assert capped["cirg"] == 12.0 and all(v <= 12.0 for v in capped.values())
    assert capped["cirg"] >= capped["goog"] > capped["bip"] and abs(sum(capped.values()) - 30.0) < 0.02
    assert allocate([], 10) == {}


def test_thin_books_are_not_picked():
    from rewards_bot.scanner import thin, book_depth
    from rewards_bot.strategy import Book
    c = config_mod.Config(min_book_depth=250, min_volume_24h=0)
    assert book_depth(Book(bids=[(0.40, 100)], asks=[(0.42, 100)])) == pytest.approx(40 + 58)
    assert thin({"depth": 98, "volume_24h": 5000}, c).startswith("thin book")
    assert thin({"depth": 400, "volume_24h": 0}, c) is None
    c.min_volume_24h = 100
    assert thin({"depth": 400, "volume_24h": 20}, c).startswith("little trading")


def test_drops_esports_and_short_events():
    for q in ("Counter-Strike: G2 vs Vitality (BO3) - PGL Major Grand Final",
              "Will Arsenal win on matchday 15?", "Dota 2: Team Spirit vs Liquid",
              "Will Bitcoin close above $100k today?", "LoL: T1 vs Gen.G Game 3 Winner"):
        assert prefilter(market(question=q, market_slug="x"), cfg(), NOW), q
    assert prefilter(market(question="Arsenal matchday 15: most corners", market_slug="x"), cfg(),
                     NOW) == "sports / esports match or short event"
    assert prefilter(market(question="Will the Fed cut rates in March 2027?"), cfg(), NOW) is None


def test_research_filters_and_editable_keywords():
    from rewards_bot.scanner import thin
    c = config_mod.Config(min_book_depth=0)
    assert thin({"depth": 500, "volume_24h": 8000, "cost": 2, "est_day": 2}, c).startswith("busy market")
    assert thin({"depth": 500, "volume_24h": 300, "cost": 2.4, "est_day": 0.4}, c).startswith("1d ROI 17%")
    assert thin({"depth": 500, "volume_24h": 300, "cost": 2.4, "est_day": 1.2}, c) is None
    c.max_volume_24h = 0
    c.min_day_roi = 0
    assert thin({"depth": 500, "volume_24h": 8000, "cost": 2.4, "est_day": 0.1}, c) is None
    m = market(question="Will the Fed cut rates in March 2027?")
    c2 = cfg()
    c2.event_terms = "fed;;[bad"
    assert prefilter(m, c2, NOW) == "sports / esports match or short event"
    c2.block_events = False
    assert prefilter(m, c2, NOW) is None
    c3 = cfg()
    c3.block_avoid = False
    assert prefilter(market(question="Highest temperature in Paris?"), c3, NOW) is None
