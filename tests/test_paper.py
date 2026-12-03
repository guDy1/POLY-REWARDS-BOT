import time

from rewards_bot import paper as paper_mod
from rewards_bot.polymarket import MarketInfo

INFO = MarketInfo("c", "m", "q", "Y", "N", 0.01, 5, 20, 4.5, 100, True, None)


def broker(tmp_path, trades):
    b = paper_mod.PaperBroker(tmp_path, 100.0)
    paper_mod.pm.recent_trades = lambda cid, since: trades
    b.s["last_trade_ts"]["c"] = 0
    return b


def t(token, side, price, size, ts=None, h="h"):
    return {"token_id": token, "side": side, "price": price, "size": size,
            "timestamp": ts or int(time.time()) + 5, "transaction_hash": h + str(price) + side + token}


def test_buy_fills_only_on_trade_through(tmp_path):
    b = broker(tmp_path, [t("Y", "SELL", 0.45, 30), t("Y", "SELL", 0.44, 30)])
    b.post("c", "Y", "BUY", 0.45, 20)
    b.match(INFO)
    assert b.positions()["Y"] == 20 and abs(b.cash() - (100 - 9.0)) < 1e-9
    assert b.open_orders("c") == []


def test_complement_buy_fills_our_no_bid(tmp_path):
    # taker buys Yes at 0.60 -> walks through our No bid at 0.45 (= Yes ask at 0.55)
    b = broker(tmp_path, [t("Y", "BUY", 0.60, 10)])
    b.post("c", "N", "BUY", 0.45, 20)
    b.match(INFO)
    assert b.positions()["N"] == 10
    assert float(b.open_orders("c")[0]["size_matched"]) == 10


def test_merge_pairs_and_report(tmp_path):
    b = broker(tmp_path, [t("Y", "SELL", 0.40, 20), t("N", "SELL", 0.50, 20)])
    b.post("c", "Y", "BUY", 0.45, 20)
    b.post("c", "N", "BUY", 0.53, 20)
    b.match(INFO)
    assert b.positions().get("Y", 0) == 0 and b.positions().get("N", 0) == 0
    assert abs(b.cash() - (100 - 20 * 0.98 + 20)) < 1e-9   # earned 2c per pair
    b.accrue_reward("c", 1.5)
    r = b.report({"c": INFO}, {"c": 0.5})
    assert r["trading_pnl"] == 0.4 and r["est_rewards"] == 1.5 and r["fills"] == 2


def test_old_trades_ignored(tmp_path):
    b = broker(tmp_path, [t("Y", "SELL", 0.30, 50, ts=1)])
    b.post("c", "Y", "BUY", 0.45, 20)
    b.match(INFO)
    assert b.positions() == {}


def test_expired_order_does_not_fill(tmp_path):
    now = int(time.time())
    b = broker(tmp_path, [t("Y", "SELL", 0.30, 50, ts=now + 400)])
    b.post("c", "Y", "BUY", 0.45, 20, expiration=now + 360)
    b.match(INFO)
    assert b.positions() == {} and b.open_orders("c", at=now + 400) == []


def test_entry_prices_average_the_buys_still_held(tmp_path):
    b = broker(tmp_path, [t("Y", "SELL", 0.40, 20, h="a"), t("Y", "SELL", 0.35, 20, h="b")])
    b.post("c", "Y", "BUY", 0.45, 10)
    b.post("c", "Y", "BUY", 0.42, 10)
    b.match(INFO)
    e = b.entry_prices({"c": INFO})
    assert abs(e["Y"] - 0.435) < 1e-9 and "N" not in e


def test_trade_before_cancel_still_fills_when_reported_late(tmp_path):
    # the trade feed lags: a trade at ts-10 is only seen after we cancelled at ts
    now = int(time.time())
    b = broker(tmp_path, [t("Y", "SELL", 0.40, 30, ts=now - 10)])
    oid = b.post("c", "Y", "BUY", 0.45, 20)
    b.s["orders"][oid]["created"] = now - 60
    b.cancel([oid])
    assert b.open_orders("c") == []                       # gone for the bot
    b.match(INFO)
    assert b.positions()["Y"] == 20                       # but the earlier trade filled it


def test_trade_after_cancel_does_not_fill(tmp_path):
    b = broker(tmp_path, [t("Y", "SELL", 0.40, 30, ts=int(time.time()) + 30)])
    oid = b.post("c", "Y", "BUY", 0.45, 20)
    b.cancel([oid])
    b.match(INFO)
    assert b.positions().get("Y", 0) == 0


def test_paper_market_sell_books_cash_and_fill(tmp_path):
    import pytest
    from rewards_bot.paper import PaperBroker
    from rewards_bot import polymarket as pm
    br = PaperBroker(tmp_path, 25.0)
    br.s["positions"]["N1"] = 20.0
    info = pm.MarketInfo("isr", "isr", "q", "Y1", "N1", 0.001, 5, 50, 4.5, 10, True, None)
    br.market_sell(info, "N1", 20.0, 0.24)
    assert br.s["positions"]["N1"] == 0 and br.s["cash"] == pytest.approx(25 + 4.8)
    assert br.s["fills"][-1]["side"] == "SELL" and br.s["fills"][-1]["token"] == "NO"
