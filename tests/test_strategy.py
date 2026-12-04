import pytest
from rewards_bot.strategy import (Book, JumpGuard, Quote, QuoteSettings, RewardParams, desired_quotes,
                                  diff_orders, estimate_share, order_score, our_q)

P = RewardParams(min_size=50, max_spread=4.5, daily_rate=250)
S = QuoteSettings(max_market_usd=50)


def book(bb=0.45, ba=0.47):
    return Book(bids=[(bb, 500), (bb - 0.01, 300)], asks=[(ba, 400), (ba + 0.01, 200)])


def test_two_sided_at_best_levels():
    q = desired_quotes(book(), P, 0.01, 0, 0, S)
    assert [(x.token, x.side, x.price, x.size) for x in q] == [("YES", "BUY", 0.45, 50), ("NO", "BUY", 0.53, 50)]
    assert sum(x.price * x.size for x in q) <= 50


def test_quotes_stay_inside_max_spread():
    # wide book: best bid 10c below mid, outside the 4.5c band -> bid pulled up into the band
    q = desired_quotes(Book([(0.30, 100)], [(0.50, 100)]), P, 0.01, 0, 0, S)
    yes_bid = [x for x in q if x.token == "YES"][0].price
    no_bid = [x for x in q if x.token == "NO"][0].price
    assert 0.40 - yes_bid < 0.045 and (1 - no_bid) - 0.40 < 0.045
    assert yes_bid < 0.50 and (1 - no_bid) > 0.30   # never crosses


def test_budget_cap_drops_second_side():
    q = desired_quotes(book(), P, 0.01, 0, 0, QuoteSettings(max_market_usd=30))
    assert len(q) == 1 and q[0].token == "YES"


def test_inventory_is_sold_instead_of_buying_more():
    q = desired_quotes(book(), P, 0.01, yes_pos=50, no_pos=0, settings=S)
    assert ("YES", "SELL", 0.47) in [x.key() for x in q]
    assert ("NO", "BUY", 0.53) not in [x.key() for x in q]
    q = desired_quotes(book(), P, 0.01, yes_pos=0, no_pos=50, settings=S)
    assert ("NO", "SELL", 0.55) in [x.key() for x in q]


def test_back_ticks():
    q = desired_quotes(book(), P, 0.01, 0, 0, QuoteSettings(back_ticks=1, max_market_usd=50))
    assert q[0].price == 0.44 and q[1].price == 0.52


def test_jump_guard_pauses_and_resumes():
    g = JumpGuard(threshold=0.03, window_s=60, cooldown_s=600)
    assert g.update(0, 0.50)
    assert g.update(30, 0.52)
    assert not g.update(40, 0.54)          # 4c move in 40s
    assert not g.update(300, 0.54)
    assert g.update(700, 0.54)


def test_diff_keeps_matching_orders_and_cancels_rest():
    toks = {"YES": "y", "NO": "n"}
    wanted = [Quote("YES", "BUY", 0.45, 50), Quote("NO", "BUY", 0.53, 50)]
    open_orders = [
        {"id": "a", "asset_id": "y", "side": "BUY", "price": "0.45", "original_size": "50", "size_matched": "0"},
        {"id": "b", "asset_id": "n", "side": "BUY", "price": "0.52", "original_size": "50", "size_matched": "0"},
    ]
    cancel, post = diff_orders(open_orders, wanted, toks)
    assert cancel == ["b"] and [p.key() for p in post] == [("NO", "BUY", 0.53)]


def test_partially_filled_order_is_replaced():
    toks = {"YES": "y", "NO": "n"}
    wanted = [Quote("YES", "BUY", 0.45, 50)]
    oo = [{"id": "a", "asset_id": "y", "side": "BUY", "price": "0.45", "original_size": "50", "size_matched": "20"}]
    cancel, post = diff_orders(oo, wanted, toks)
    assert cancel == ["a"] and len(post) == 1


def test_scoring():
    assert order_score(4.5, 0) == 1 and order_score(4.5, 4.5) == 0
    b = book()
    q = desired_quotes(b, P, 0.01, 0, 0, S)
    ours = our_q(b, q, P)
    assert ours > 0 and 0 < estimate_share(b, P, ours) < 1


def test_expiring_orders_are_renewed():
    toks = {"YES": "y", "NO": "n"}
    wanted = [Quote("YES", "BUY", 0.45, 50)]
    oo = [{"id": "a", "asset_id": "y", "side": "BUY", "price": "0.45", "original_size": "50", "size_matched": "0",
           "expiration": "1090"}]
    assert diff_orders(oo, wanted, toks, now=1000, min_life_s=60) == ([], [])
    cancel, post = diff_orders(oo, wanted, toks, now=1050, min_life_s=60)
    assert cancel == ["a"] and len(post) == 1


def test_never_buys_above_max_buy_price():
    # mid 0.935: the Yes bid (0.93) is above 0.90, so only the cheap No side is bought
    q = desired_quotes(book(0.93, 0.94), P, 0.01, 0, 0, S)
    assert [(x.token, x.side) for x in q] == [("NO", "BUY")]
    # mid 0.065: the No bid (0.93) is too expensive, the Yes bid is fine
    q = desired_quotes(book(0.06, 0.07), P, 0.01, 0, 0, S)
    assert [(x.token, x.side) for x in q] == [("YES", "BUY")]
    # held shares are still sold whatever the price
    q = desired_quotes(book(0.93, 0.94), P, 0.01, yes_pos=50, no_pos=0, settings=S)
    assert ("YES", "SELL", 0.94) in [x.key() for x in q]


def test_held_shares_are_not_sold_below_entry_plus_1c():
    # bought Yes at 0.50, price dipped to 0.45/0.47: offer at 0.51, not at the 0.47 ask
    q = desired_quotes(book(), P, 0.01, yes_pos=50, no_pos=0, settings=S, yes_entry=0.50)
    assert ("YES", "SELL", 0.51) in [x.key() for x in q]
    # price above entry: keep the higher market ask
    q = desired_quotes(book(), P, 0.01, yes_pos=50, no_pos=0, settings=S, yes_entry=0.40)
    assert ("YES", "SELL", 0.47) in [x.key() for x in q]
    # No shares bought at 0.60 (market No bid side is at 0.55): offer at 0.61
    q = desired_quotes(book(), P, 0.01, yes_pos=0, no_pos=50, settings=S, no_entry=0.60)
    assert ("NO", "SELL", 0.61) in [x.key() for x in q]


def test_never_adds_to_a_token_already_held():
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, desired_quotes
    book = Book(bids=[(0.10, 500)], asks=[(0.12, 500)])
    params = RewardParams(20, 3.5, 50)
    s = QuoteSettings(max_market_usd=6)
    # holding 20 YES (bought at 0.13): sell them, and no new YES bid at 0.10 (no averaging down)
    q = desired_quotes(book, params, 0.01, 20, 0, s, 5, yes_entry=0.13)
    assert [(x.token, x.side) for x in q] == [("YES", "SELL")]
    # flat: a YES bid as before
    q = desired_quotes(book, params, 0.01, 0, 0, s, 5)
    assert ("YES", "BUY") in [(x.token, x.side) for x in q]


def test_orders_grow_to_use_a_bigger_budget():
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, desired_quotes
    book = Book(bids=[(0.20, 500)], asks=[(0.22, 500)])
    params = RewardParams(20, 3.5, 50)
    q = desired_quotes(book, params, 0.01, 0, 0, QuoteSettings(max_market_usd=10, fill_budget=True), 5)
    yes = [x for x in q if x.token == "YES"][0]
    assert yes.size == 50            # all $10 / 0.20: 20 NO at 0.78 ($15.60) doesn't fit, so none is kept for it
    assert [x.token for x in q] == ["YES"]
    q = desired_quotes(book, params, 0.01, 0, 0, QuoteSettings(max_market_usd=10), 5)
    assert [x for x in q if x.token == "YES"][0].size == 20


def test_fill_budget_uses_whole_budget_on_the_only_affordable_side():
    """The Dec 3 bug: $4.73 for a market at 11c gave 21 YES ($2.31), half kept for an unaffordable NO."""
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, desired_quotes
    book = Book(bids=[(0.11, 500)], asks=[(0.12, 500)])
    q = desired_quotes(book, RewardParams(20, 4.5, 300), 0.01, 0, 0,
                       QuoteSettings(max_market_usd=4.73, fill_budget=True), 1.0)
    assert [(x.token, x.side, x.size) for x in q] == [("YES", "BUY", 43)]


def test_fill_budget_picks_two_sides_near_50c_and_one_side_when_cheap():
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, desired_quotes
    s = QuoteSettings(max_market_usd=40, fill_budget=True)
    # Near 50c both sides cost the same: two-sided scores fully, one side only 1/3.
    q = desired_quotes(Book(bids=[(0.49, 500)], asks=[(0.51, 500)]), RewardParams(20, 4.5, 100), 0.01,
                       0, 0, s, 1.0)
    assert sorted((x.token, x.size) for x in q) == [("NO", 40), ("YES", 40)]
    # At 20c, 210 YES shares at 1/3 score beat 40 + 40 two-sided.
    q = desired_quotes(Book(bids=[(0.19, 500)], asks=[(0.21, 500)]), RewardParams(20, 4.5, 100), 0.01,
                       0, 0, s, 1.0)
    assert [(x.token, x.size) for x in q] == [("YES", 210)]


def test_exit_depth_counts_bids_within_2c_of_the_best():
    from rewards_bot.strategy import Book, exit_depth
    b = Book(bids=[(0.40, 100), (0.39, 50), (0.37, 1000)], asks=[(0.42, 10), (0.44, 20), (0.47, 500)])
    assert exit_depth(b, "YES") == pytest.approx(40 + 19.5)          # 0.37 is 3c away
    assert exit_depth(b, "NO") == pytest.approx(0.58 * 10 + 0.56 * 20)
    assert exit_depth(Book(bids=[], asks=[]), "YES") == 0.0


def test_never_buys_below_min_buy_price():
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, desired_quotes
    book = Book(bids=[(0.11, 500)], asks=[(0.12, 500)])
    q = desired_quotes(book, RewardParams(20, 4.5, 300), 0.01, 0, 0,
                       QuoteSettings(max_market_usd=50, min_buy_price=0.20), 1.0)
    assert [(x.token, x.side) for x in q] == [("NO", "BUY")]        # YES at 11c is below the floor
    q = desired_quotes(book, RewardParams(20, 4.5, 300), 0.01, 0, 0,
                       QuoteSettings(max_market_usd=50, min_buy_price=0.20, max_buy_price=0.80), 1.0)
    assert q == []                                                   # NO at 88c is above the cap


def test_sides_info_says_why_only_one_side_is_quoted():
    from rewards_bot.strategy import Book, RewardParams, QuoteSettings, Quote, sides_info
    book = Book(bids=[(0.11, 500)], asks=[(0.12, 500)])
    p = RewardParams(20, 4.5, 300)
    s = QuoteSettings(max_market_usd=4.73)
    assert sides_info(book, p, 0.01, 0, 0, s, 1.0, [Quote("YES", "BUY", 0.11, 43)]) == \
        ("YES only", "NO min $17.60 > $4.73")
    assert sides_info(book, p, 0.01, 0, 0, QuoteSettings(max_market_usd=50, max_buy_price=0.8), 1.0,
                      [Quote("YES", "BUY", 0.11, 43)])[1] == "NO 88c > max buy 80c"
    assert sides_info(book, p, 0.01, 0, 0, QuoteSettings(max_market_usd=50), 1.0,
                      [Quote("YES", "BUY", 0.11, 300)])[1] == "one side scores more per $"
    assert sides_info(book, p, 0.01, 0, 0, s, 1.0,
                      [Quote("YES", "BUY", 0.11, 20), Quote("NO", "BUY", 0.88, 20)]) == ("YES + NO", "")
    assert sides_info(book, p, 0.01, 0, 20, s, 1.0, [Quote("NO", "SELL", 0.89, 20)]) == ("sell held NO", "")


def test_exit_depth_floor_cuts_or_drops_buys():
    from rewards_bot.strategy import Book, Quote, fit_exit_depth
    # Curve25519 on Dec 4: ~$24 of YES bids within 2c against a $4.68 order
    book = Book(bids=[(0.09, 200), (0.08, 75)], asks=[(0.11, 500)])
    want = [Quote("YES", "BUY", 0.09, 52)]
    assert fit_exit_depth(want, book, 0, 20) == (want, "")                 # off
    q, note = fit_exit_depth(want, book, 10, 20)                            # $2.40 fits 26 shares
    assert q[0].size == 26 and note == "YES cut to 26 shares (exit depth $24)"
    q, note = fit_exit_depth(want, book, 15, 20)                            # $1.60: under 20 shares
    assert q == [] and note.startswith("exit depth $24 < 15x")
    q, note = fit_exit_depth(want, book, 2, 20)                             # $24 / 2 = $12 >= $4.68
    assert q == want and note == ""
    q, note = fit_exit_depth([Quote("YES", "BUY", 0.09, 200)], book, 2, 20)
    assert q[0].size == 133 and "cut to 133" in note                       # $12 / 0.09
    sell = [Quote("NO", "SELL", 0.9, 20)]
    assert fit_exit_depth(sell, book, 10, 20)[0] == sell                    # sells are never cut


def test_scanner_skips_a_thin_exit():
    from types import SimpleNamespace
    from rewards_bot import scanner
    cfg = SimpleNamespace(min_book_depth=0, min_volume_24h=0, max_volume_24h=0, min_day_roi=0)
    r = {"exit_ok": False, "exit_note": "exit depth $24 < 10x a YES order", "depth": 600}
    assert scanner.thin(r, cfg) == "thin exit (exit depth $24 < 10x a YES order)"
    assert scanner.thin({"exit_ok": True, "depth": 600}, cfg) is None
