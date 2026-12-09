"""v1.49: the hedge prices our whole size against the book (walked price), holds on a 20%+ drop of
that price, and never sells more than HEDGE_MAX_SLIP (2c) under the best bid."""
import pytest

from rewards_bot.strategy import Book, walk_price
from test_v146 import events, make


def thin(bid=0.15):
    """Dec 9 Russian warhead: 0.15 on top, then thin bids down the book."""
    return {"c1": Book(bids=[(bid, 10), (0.12, 15), (0.10, 40)], asks=[(0.17, 100)])}


def test_walk_price_yes_no_and_thin_books():
    b = Book(bids=[(0.15, 10), (0.12, 15), (0.10, 40)], asks=[(0.20, 30), (0.25, 50)])
    avg, taken = walk_price(b, "YES", 57, floor=0.13)
    assert avg == pytest.approx((1.5 + 1.8 + 3.2) / 57) and taken == 10
    avg, taken = walk_price(b, "NO", 40, floor=0.78)            # NO bids: 0.80 x30, 0.75 x50
    assert avg == pytest.approx((0.8 * 30 + 0.75 * 10) / 40) and taken == 30
    avg, _ = walk_price(Book(bids=[(0.15, 10)], asks=[]), "YES", 20)
    assert avg == pytest.approx(0.15)                           # book can't take it all: last level
    assert walk_price(Book(bids=[], asks=[]), "YES", 5) is None


def test_thin_book_holds_even_when_the_top_bid_is_under_20pct(tmp_path):
    b = make(tmp_path)
    b.entry["y"] = 0.18
    import time
    b.held_since["y"] = time.time() - 600
    b.check_hedges({"y": 57.0}, thin())                          # bid 17% under, walked ~36% under
    h = events(tmp_path, "hedge_held")[0]
    assert h["bid"] == 0.15 and h["walked"] < 0.12 and h["drop"] > 0.3
    assert not events(tmp_path, "hedge") and "y" in b.state.data["holds"]


def test_deep_book_sells_with_a_2c_floor(tmp_path, monkeypatch):
    import time
    b = make(tmp_path)
    b.entry["y"] = 0.18
    b.held_since["y"] = time.time() - 600
    sold = []
    b.client = object()
    monkeypatch.setattr(b, "cancel_market", lambda info, why: None)
    monkeypatch.setattr(b, "kill_sell", lambda row, protos, event="", floor=None: sold.append((event, floor)))
    deep = {"c1": Book(bids=[(0.16, 100)], asks=[(0.18, 100)])}
    b.check_hedges({"y": 57.0}, deep)
    h = events(tmp_path, "hedge")[0]
    assert h["walked"] == 0.16 and h["floor"] == 0.14 and h["result"] == pytest.approx(-1.14)
    assert sold == [("hedge_sell", 0.14)]


def test_kill_sell_passes_the_floor_as_the_order_limit(tmp_path, monkeypatch):
    from rewards_bot import polymarket as pm
    seen = []

    class C:
        def create_market_order(self, args):
            seen.append(args.price)
            return "o"

        def post_order(self, order, kind):
            return {"success": True, "takingAmount": "1.4", "makingAmount": "10"}

    b = make(tmp_path)
    b.client = C()
    row = {"token_id": "y", "condition_id": "c1", "slug": "s", "outcome": "YES", "size": 57, "price": 0.16}
    assert b.kill_sell(row, {"c1": "v1"}, event="hedge_sell", floor=0.14)
    assert b.kill_sell(row, {"c1": "v1"})                        # kill switch: no limit
    assert seen == [0.14, 0]
    assert events(tmp_path, "hedge_sell")[0]["floor"] == 0.14
