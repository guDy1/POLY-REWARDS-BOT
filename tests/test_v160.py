"""v1.60: no-buy cooldowns survive a restart, a buy cancelled in the Orders tab stays off, faster Stop."""
import json
import time

from rewards_bot import bot as bot_mod
from test_v155 import live_bot


def test_hedge_cooldown_survives_a_restart(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.pos_stop_until["m"] = time.time() + 1800
    b.pos_stop_until["old"] = time.time() - 1
    b.save_cooldowns()
    b2, _ = live_bot(tmp_path, monkeypatch)
    assert "m" in b2.pos_stop_until and "old" not in b2.pos_stop_until


def test_cancelled_bot_buy_stays_off(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    b.own_orders = [{"id": "b1", "cid": "m", "side": "BUY", "token": "YES", "price": 0.4, "size": 20}]
    (b.cfg.state_dir / "cancel-1.req").write_text("b1")
    b.order_requests()
    assert client.cancelled_ids == ["b1"]
    key = "m|Y"
    assert b.no_buy_until[key] > time.time() + 29 * 60
    b2, _ = live_bot(tmp_path, monkeypatch)                  # kept across a restart too
    assert key in b2.no_buy_until
    ev = [json.loads(l) for l in (b.cfg.state_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "manual_cancel" and e.get("token") == "YES" for e in ev)


def test_cancelled_exit_sell_sets_no_cooldown(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    b.own_orders = [{"id": "s1", "cid": "m", "side": "SELL", "token": "YES", "price": 0.45, "size": 20}]
    (b.cfg.state_dir / "cancel-1.req").write_text("s1")
    b.order_requests()
    assert b.no_buy_until == {}


def test_shutdown_cancels_and_says_stopped(tmp_path, monkeypatch):
    b, client = live_bot(tmp_path, monkeypatch)
    calls = []
    client.cancel_all = lambda: calls.append("cancel")
    monkeypatch.setattr(bot_mod.Bot, "final_transfer_check", lambda self: calls.append("check"))
    b.shutdown()
    assert sorted(calls) == ["cancel", "check"]
    assert json.loads(b.status_file.read_text())["state"] == "stopped"
