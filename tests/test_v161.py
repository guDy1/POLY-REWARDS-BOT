"""v1.61: hand-placed orders come back after Stop/Start, the fill-risk rule, Back off 1 tick default."""
import json
import time

from rewards_bot import bot as bot_mod
from rewards_bot import scanner
from rewards_bot.strategy import Book, Quote, RewardParams, fill_loss_day, fill_risk_pick, queue_ahead
from test_v155 import live_bot


def book():
    # YES bids: 0.30 x 10 (best), 0.29 x 60, 0.28 x 0; asks from 0.32
    return Book(bids=[(0.30, 10.0), (0.29, 60.0), (0.27, 40.0)], asks=[(0.32, 50.0), (0.33, 80.0)])


def test_queue_ahead_counts_bids_above_and_at_our_price():
    b = book()
    assert queue_ahead(b, "YES", 0.30, 0.01) == 10
    assert queue_ahead(b, "YES", 0.29, 0.01) == 70
    assert queue_ahead(b, "YES", 0.30, 0.01, own=10) == 0
    assert queue_ahead(b, "NO", 0.68, 0.01) == 50          # NO bid 0.68 = YES ask 0.32


def test_fill_loss_only_counts_the_part_past_the_queue():
    # one 100-share sell in the hour, 70 in front, our 20: 20 shares/hour -> 480/day x 3c
    assert abs(fill_loss_day([100.0, 5.0], 70.0, 20.0, 3600, 0.03) - 14.4) < 1e-9
    assert fill_loss_day([50.0], 70.0, 20.0, 3600, 0.03) == 0.0
    assert fill_loss_day([], 0.0, 20.0, 3600, 0.03) == 0.0


def test_pick_keeps_quiet_bid_backs_off_or_skips_after_big_sells():
    b = book()
    p = RewardParams(20, 3.5, 20.0)
    q = Quote("YES", "BUY", 0.30, 20)
    kept, info = fill_risk_pick(b, p, 0.01, q, [], 3600, 0.03)
    assert kept.price == 0.30 and info["ticks_back"] == 0
    moved, info = fill_risk_pick(b, p, 0.01, q, [30.0], 3600, 0.03)     # gets past 10, not past 70
    assert moved is not None and moved.price == 0.29 and info["ticks_back"] == 1
    gone, info = fill_risk_pick(b, p, 0.01, q, [500.0] * 5, 3600, 0.03)
    assert gone is None and info["loss_day"] > info["reward_day"]


def test_taker_sell_sizes_by_token_and_window():
    now = time.time()
    rows = [{"timestamp": now - 10, "side": "SELL", "token_id": "Y", "size": 40},
            {"timestamp": now - 10, "side": "BUY", "token_id": "N", "size": 25},     # hits the YES bid
            {"timestamp": now - 10, "side": "BUY", "token_id": "Y", "size": 7},      # hits the NO bid
            {"timestamp": now - 7200, "side": "SELL", "token_id": "Y", "size": 999}]  # too old
    out = scanner.taker_sell_sizes(rows, "Y", now - 3600)
    assert sorted(out["YES"]) == [25.0, 40.0] and out["NO"] == [7.0]


def test_stop_keeps_hand_orders_and_start_places_them_again(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    b.manual_orders = {"h1": {"market": "mkt", "token": "YES", "side": "SELL", "price": 0.5, "size": 30,
                              "at": time.time()}}
    b.shutdown()
    saved = json.loads((tmp_path / "manual_orders.json").read_text())
    assert saved["h1"]["repost"] is True
    b2, _ = live_bot(tmp_path, monkeypatch)
    placed = []

    def post(self, info, q, ttl=None, post_only=True):
        placed.append((q.token, q.side, q.price, q.size, ttl))
        return "h2"
    monkeypatch.setattr(bot_mod.Bot, "post", post)
    b2.repost_manual({"Y": 25.0})                     # only 25 shares left: sell those
    assert placed == [("YES", "SELL", 0.5, 25.0, 0)]
    assert list(b2.manual_orders) == ["h2"] and "repost" not in b2.manual_orders["h2"]
    ev = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "manual_reposted" and e["ok"] for e in ev)


def test_hand_sell_not_reposted_when_shares_are_gone(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.manual_orders = {"h1": {"market": "mkt", "token": "YES", "side": "SELL", "price": 0.5, "size": 30,
                              "repost": True}}
    monkeypatch.setattr(bot_mod.Bot, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("posted")))
    b.repost_manual({"Y": 0.0})
    assert b.manual_orders == {}


def test_back_off_defaults_to_one_tick_and_old_off_is_moved_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from rewards_bot import config
    import control_panel as cp
    for k in ("BACK_TICKS", "FILL_RISK", "FILL_RISK_MIN"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "m.json").write_text(json.dumps({"markets": []}))
    c = config.load(str(tmp_path / "m.json"))
    assert c.back_ticks == 1 and c.fill_risk and c.fill_risk_window_s == 3600
    assert cp.DEFAULT_BACK == "1 tick"
    fake = SimpleNamespace(p=SimpleNamespace(dir=str(tmp_path), modes=[]))
    fake.choice_path = lambda: str(tmp_path / "panel_settings.json")
    (tmp_path / "panel_settings.json").write_text(json.dumps({"back": "off"}))
    assert cp.Panel.load_choice(fake)["back"] == "1 tick"              # old saved "off": moved once
    (tmp_path / "panel_settings.json").write_text(json.dumps({"back": "off", "v161": True}))
    assert cp.Panel.load_choice(fake)["back"] == "off"                 # chosen after v1.61: kept
    assert cp.rule_defaults()["FILL_RISK"]["on"] is True
    assert cp.rules_env({})["FILL_RISK"] == "true" and cp.rules_env({})["FILL_RISK_MIN"] == "60"


def test_bot_applies_the_rule_and_logs_the_choice(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.cfg.fill_risk = True
    info = b.infos["m"]
    p = RewardParams(20, 3.5, 20.0)
    monkeypatch.setattr(bot_mod.Bot, "recent_sells", lambda self, cid, info: {"YES": [500.0] * 5, "NO": []})
    out = b.apply_fill_risk("m", info, book(), p, [Quote("YES", "BUY", 0.30, 20), Quote("YES", "SELL", 0.33, 5)])
    assert [q.side for q in out] == ["SELL"] and b.fill_skipped.get("m") is True
    assert b.fill_danger[("m", "YES")] == 500.0
    ev = [json.loads(l) for l in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "fill_risk" and e["choice"] == "skip" for e in ev)
