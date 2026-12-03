"""Trade history: buys matched with what closed them."""
from rewards_bot import history as th


def t(ts, side, size, price, token="YES", tid="Y1", slug="m", kind="trade", cid="c1", usdc=0.0):
    return {"ts": ts, "slug": slug, "token": token, "token_id": tid, "cid": cid, "kind": kind,
            "side": side, "size": size, "price": price, "usdc": usdc}


def test_buy_then_sells_first_in_first_out():
    trades = [t(100, "BUY", 20, 0.13), t(200, "BUY", 20, 0.10), t(300, "SELL", 30, 0.12)]
    closed, open_ = th.round_trips(trades, None, [])
    assert len(closed) == 1
    c = closed[0]
    assert c["size"] == 30 and c["opened"] == 100 and abs(c["buy"] - (20 * 0.13 + 10 * 0.10) / 30) < 1e-4
    assert abs(c["pnl"] - (30 * 0.12 - 3.6)) < 1e-4 and c["how"] == "outside the bot"
    assert open_[0]["size"] == 10 and open_[0]["buy"] == 0.10


def test_sale_is_labelled_from_the_bot_events():
    trades = [t(100, "BUY", 20, 0.13, slug="pedro"), t(1000, "SELL", 20, 0.12, slug="pedro")]
    events = [{"event": "hedge_sell", "market": "pedro", "_epoch": 1003}]
    assert th.round_trips(trades, None, events)[0][0]["how"] == "hedge (market sell)"
    events = [{"event": "fill", "side": "SELL", "market": "pedro", "_epoch": 1050}]
    assert th.round_trips(trades, None, events)[0][0]["how"] == "bot sale (resting sell)"


def test_resolved_but_not_redeemed_counts_as_closed():
    trades = [t(100, "BUY", 40, 0.115, slug="g2")]
    positions = [{"token_id": "Y1", "current_price": 0.0, "redeemable": True}]
    closed, open_ = th.round_trips(trades, positions, [], now=5000)
    assert open_ == [] and closed[0]["how"] == "resolved, not redeemed" and closed[0]["pnl"] == -4.6


def test_redeem_and_merge():
    trades = [t(100, "BUY", 20, 0.30), t(200, "REDEEM", 20, 0.0, kind="redeem", usdc=20.0)]
    trades[1]["side"] = ""
    c = th.round_trips(trades, None, [])[0][0]
    assert c["sell"] == 1.0 and abs(c["pnl"] - 14.0) < 1e-6 and c["how"] == "resolved (redeemed)"
    trades = [t(100, "BUY", 20, 0.40), t(110, "BUY", 20, 0.55, token="NO", tid="N1"),
              t(120, "", 20, 0, kind="merge", usdc=20.0)]
    closed, open_ = th.round_trips(trades, None, [])
    assert open_ == [] and len(closed) == 2
    assert abs(sum(c["pnl"] for c in closed) - 20 * (1 - 0.95)) < 1e-6     # the pair's spread


def test_positions_gone_from_the_wallet_are_not_shown_open():
    trades = [t(100, "BUY", 20, 0.13)]
    assert th.round_trips(trades, [], [])[1] == []
    rows = th.round_trips(trades, [{"token_id": "Y1", "current_price": 0.12}], [])[1]
    assert rows[0]["value"] == 2.4 and abs(rows[0]["pnl"] + 0.2) < 1e-9


def test_fill_status():
    closed = [{"opened": 100, "closed": 900, "slug": "m", "token": "YES", "size": 20, "buy": 0.13,
               "sell": 0.12, "how": "kill switch", "pnl": -0.2}]
    assert th.fill_status("m", "YES", 100, closed, []) == "closed @ 0.12 (kill switch): -$0.20"
    assert th.fill_status("m", "YES", 100, [], [{"slug": "m", "token": "YES", "opened": 100}]) == "still held"
    assert th.fill_status("x", "YES", 100, closed, []) == ""


def test_bot_sale_label_from_its_own_fill():
    events = [{"event": "fill", "market": "m", "token": "YES", "side": "SELL", "_epoch": 200}]
    trades = [{"ts": 100, "slug": "m", "token": "YES", "token_id": "1", "cid": "c", "kind": "trade",
               "side": "BUY", "size": 10, "price": 0.4, "usdc": 4},
              {"ts": 200, "slug": "m", "token": "YES", "token_id": "1", "cid": "c", "kind": "trade",
               "side": "SELL", "size": 10, "price": 0.41, "usdc": 4.1}]
    closed, _ = th.round_trips(trades, None, events)
    assert closed[0]["how"] == "bot sale (resting sell)" and abs(closed[0]["pnl"] - 0.1) < 1e-9


def test_wallet_rows_are_read():
    act = [{"type": "TRADE", "timestamp": 5, "slug": "m", "outcome": "Yes", "token_id": "1", "condition_id": "c",
            "side": "BUY", "size": 20, "price": 0.1, "usdc_size": 2},
           {"type": "REWARD", "timestamp": 6}]
    rows = th.wallet_trades(act)
    assert len(rows) == 1 and rows[0]["token"] == "YES" and rows[0]["kind"] == "trade"


def test_resolved_position_closes_when_the_market_resolved_not_now():
    trades = [{"ts": 100, "slug": "g2", "token": "YES", "token_id": "1", "cid": "c", "kind": "trade",
               "side": "BUY", "size": 40, "price": 0.115, "usdc": 4.6}]
    pos = [{"token_id": "1", "current_price": 0, "redeemable": True, "last_event_at": 5000}]
    closed, open_ = th.round_trips(trades, pos, [], now=99999)
    assert open_ == [] and closed[0]["closed"] == 5000 and closed[0]["how"] == "resolved, not redeemed"


def test_rewards_are_split_over_the_trades_of_a_market():
    quotes = [{"market": "m", "_epoch": t, "est_reward_day": 8.64} for t in range(0, 1001, 100)]
    quotes.append({"market": "m", "_epoch": 5000, "est_reward_day": 8.64})     # after a gap: not counted
    closed = [{"slug": "m", "closed": 400}, {"slug": "m", "closed": 1000}]
    th.reward_windows(quotes, closed, [], now=6000)
    # 8.64 $/day = 0.0001 $/s: 400 s, then 600 s
    assert closed[0]["est_rewards"] == 0.04 and closed[1]["est_rewards"] == 0.06
