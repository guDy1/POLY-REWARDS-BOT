from copytrader import backtest, discovery


def t(cond, outcome, size, price, side="BUY", asset="a"):
    return {"conditionId": cond, "outcome": outcome, "size": size, "price": price, "side": side, "asset": asset}


def test_directional_ratio_one_sided():
    assert discovery.directional_ratio([t("m1", "Yes", 10, 0.5), t("m1", "Yes", 5, 0.6)]) == 1.0


def test_directional_ratio_hedged():
    assert discovery.directional_ratio([t("m1", "Yes", 10, 0.5), t("m1", "No", 10, 0.5)]) == 0.5


def test_copy_pnl_below_trader_pnl():
    r = backtest.run("w", [t("m1", "Yes", 100, 0.4, asset="y")], {"y": 1.0})
    assert r.trader_pnl == 60
    assert 0 < r.copy_pnl < r.trader_pnl
