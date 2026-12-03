"""The fast check pulls quotes within seconds of a price jump, between the normal cycles."""
from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm
from rewards_bot.polymarket import MarketInfo

INFO = MarketInfo("c", "m", "q", "Y", "N", 0.01, 5, 20, 4.5, 100, True, None)


def book(bid, ask):
    return {"asset_id": "Y", "bids": [{"price": str(bid), "size": "100"}],
            "asks": [{"price": str(ask), "size": "100"}]}


def test_fast_check_pulls_quotes_on_a_jump(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    b.infos = {"c": INFO}
    b.quoting = {"c"}
    resting = {"c": [{"id": "o1"}, {"id": "o2"}]}
    monkeypatch.setattr(b, "open_orders", lambda cid: list(resting.get(cid, [])))
    monkeypatch.setattr(b, "cancel", lambda ids: resting.update(c=[o for o in resting["c"]
                                                                   if o["id"] not in ids]))

    monkeypatch.setattr(pm, "order_books", lambda ids: {"Y": book(0.45, 0.47)})
    b.fast_check()
    assert len(resting["c"]) == 2                        # no move: quotes stay

    monkeypatch.setattr(pm, "order_books", lambda ids: {"Y": book(0.40, 0.42)})   # mid -5c
    b.fast_check()
    assert resting["c"] == []                            # pulled at once
    assert "c" not in b.quoting and b.guards["c"].paused_until > 0


def test_fast_check_skips_markets_without_buy_quotes(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    b.infos = {"c": INFO}
    called = []
    monkeypatch.setattr(pm, "order_books", lambda ids: called.append(ids) or {})
    b.fast_check()
    assert called == []                                   # nothing quoted, no request
