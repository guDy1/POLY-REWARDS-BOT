"""v1.63: price history from the data API (CLOB's was retired), Hedge after 60 min by default, a passive
exit at the best ask before any market sell, and a Hedge after box that takes any number."""
import json
import time
import types

import pytest

import control_panel as cp
from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm
from rewards_bot.strategy import Book, QuoteSettings, RewardParams, desired_quotes
from test_v146 import events


def test_price_history_reads_the_data_api_with_paging(monkeypatch):
    calls = []

    def fake(url, params=None, tries=4):
        calls.append((url, dict(params)))
        if "cursor" not in params:
            return {"data": [{"timestamp": 120, "price": 0.2}, {"timestamp": 60, "price": 0.1}],
                    "pagination": {"has_more": True, "next_cursor": "abc"}}
        return {"data": [{"timestamp": 180, "price": 0.3}], "pagination": {"has_more": False}}

    monkeypatch.setattr(pm, "_get", fake)
    assert pm.price_history("tok", 0, 200) == [(60.0, 0.1), (120.0, 0.2), (180.0, 0.3)]
    url, p = calls[0]
    assert url == f"{pm.DATA}/v2/prices-history" and "clob" not in url
    assert p == {"token_id": "tok", "start": 0, "end": 200, "bucket_seconds": 60}
    assert calls[1][1]["cursor"] == "abc"


def test_price_history_empty(monkeypatch):
    monkeypatch.setattr(pm, "_get", lambda url, params=None, tries=4: {"data": [], "pagination": {}})
    assert pm.price_history("tok", 0, 10) == []


def test_new_defaults(monkeypatch):
    c = config_mod.Config()
    assert c.hedge_after_s == 3600 and c.passive_exit_s == 1800
    monkeypatch.delenv("HEDGE_AFTER_MIN", raising=False)
    monkeypatch.delenv("PASSIVE_EXIT_MIN", raising=False)
    loaded = config_mod.load()
    assert loaded.hedge_after_s == 3600 and loaded.passive_exit_s == 1800
    assert cp.DEFAULT_HEDGE == "60 min" and "60 min" in cp.HEDGE_CHOICES


def make(tmp_path, **kw):
    cfg = config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path, **kw)
    b = bot_mod.Bot(cfg)
    b.infos = {"c1": pm.MarketInfo("c1", "amazon", "", "y", "n", 0.01, 5, 20, 3.5, 50, True, None)}
    return b


def test_passive_exit_before_the_market_sell(tmp_path, monkeypatch):
    b = make(tmp_path, hedge_after_s=3600, passive_exit_s=1800)
    sold = []
    b.client = object()
    monkeypatch.setattr(b, "cancel_market", lambda info, why: None)
    monkeypatch.setattr(b, "kill_sell", lambda row, protos, event="", floor=None: sold.append(event))
    b.entry["y"] = 0.30
    bk = {"c1": Book(bids=[(0.28, 100)], asks=[(0.30, 100)])}       # 7% under entry: no big-drop hold
    b.held_since["y"] = time.time() - 1800
    b.check_hedges({"y": 20.0}, bk)
    assert not sold and not events(tmp_path, "passive_exit")     # 30 min: still waiting at entry + edge
    b.held_since["y"] = time.time() - 3601
    b.check_hedges({"y": 20.0}, bk)
    assert not sold and events(tmp_path, "passive_exit") and "y" in b.passive_exit
    b.passive_exit["y"] -= 1801                                     # 30 more minutes, still held
    b.check_hedges({"y": 20.0}, bk)
    assert sold == ["hedge_sell"] and events(tmp_path, "hedge")


def test_passive_exit_off_sells_at_once(tmp_path, monkeypatch):
    b = make(tmp_path, hedge_after_s=180, passive_exit_s=0)
    sold = []
    b.client = object()
    monkeypatch.setattr(b, "cancel_market", lambda info, why: None)
    monkeypatch.setattr(b, "kill_sell", lambda row, protos, event="", floor=None: sold.append(event))
    b.entry["y"] = 0.30
    b.held_since["y"] = time.time() - 200
    b.check_hedges({"y": 20.0}, {"c1": Book(bids=[(0.28, 100)], asks=[(0.30, 100)])})
    assert sold == ["hedge_sell"]


def test_passive_exit_is_cleared_when_the_shares_are_gone(tmp_path):
    b = make(tmp_path)
    b.held_since["y"] = time.time() - 4000
    b.passive_exit["y"] = time.time()
    b.check_hedges({"y": 0.0}, {"c1": Book(bids=[(0.28, 100)], asks=[(0.30, 100)])})
    assert "y" not in b.passive_exit


def test_without_entry_floor_the_sell_rests_at_the_ask():
    bk = Book(bids=[(0.25, 100)], asks=[(0.27, 100)])
    params = RewardParams(min_size=20, max_spread=3.5, daily_rate=50)
    s = QuoteSettings()
    floor = [q for q in desired_quotes(bk, params, 0.01, 20.0, 0.0, s, 5, yes_entry=0.30)
             if q.side == "SELL"][0]
    passive = [q for q in desired_quotes(bk, params, 0.01, 20.0, 0.0, s, 5, yes_entry=None)
               if q.side == "SELL"][0]
    assert floor.price >= 0.31 - 1e-9 and passive.price == pytest.approx(0.27)


@pytest.mark.parametrize("txt,mins", [("60", 60), ("60 min", 60), ("90 minutes", 90), ("2h", 120),
                                      ("1.5 hours", 90), ("2,5", 2.5), ("off", 0), ("", 0),
                                      ("10080", 10080)])
def test_hedge_box_takes_any_number(txt, mins):
    assert cp.hedge_minutes(txt) == pytest.approx(mins)


@pytest.mark.parametrize("txt", ["abc", "-5", "10081", "8 days"])
def test_hedge_box_rejects_bad_input(txt):
    with pytest.raises(ValueError):
        cp.hedge_minutes(txt)


def test_saved_3_min_moves_to_60_once(tmp_path):
    fake = types.SimpleNamespace(choice_path=lambda: str(tmp_path / "panel_settings.json"),
                                 p=types.SimpleNamespace(modes=["Live (REAL MONEY)"]))
    (tmp_path / "panel_settings.json").write_text(json.dumps({"hedge": "3 min", "v161": True}))
    assert cp.Panel.load_choice(fake)["hedge"] == "60 min"
    (tmp_path / "panel_settings.json").write_text(json.dumps({"hedge": "3 min", "v161": True, "v163": True}))
    assert cp.Panel.load_choice(fake)["hedge"] == "3 min"
    (tmp_path / "panel_settings.json").write_text(json.dumps({"hedge": "15 min", "v161": True}))
    assert cp.Panel.load_choice(fake)["hedge"] == "15 min"
