"""v1.62: rules saved in the panel apply to the running bot without Stop / Start."""
import json
import os

import pytest

import control_panel as cp
from rewards_bot import config as config_mod
from test_v155 import live_bot


def test_every_panel_rule_is_known_to_the_bot():
    assert {r[0] for r in cp.RULES} == set(config_mod.RULE_FIELDS)


def test_rule_values_read_like_load(monkeypatch):
    env = cp.rules_env(cp.rule_defaults())
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = config_mod.load()
    for field, v in config_mod.rule_values(env).items():
        assert getattr(c, field) == v, field


def test_saved_rules_apply_to_the_running_bot(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    rules = cp.load_rules(str(tmp_path))
    rules["MAX_BUY_PRICE"]["value"] = 0.7
    rules["JUMP_THRESHOLD"]["value"] = 5            # cents
    rules["HEDGE_COOLDOWN_MIN"]["value"] = 10
    rules["BLOCK_EVENTS"]["on"] = False
    b.guards["m"] = cp_guard = __import__("rewards_bot.strategy", fromlist=["JumpGuard"]).JumpGuard()
    b.last_scan = 123.0
    assert cp.send_live_rules(str(b.cfg.state_dir), rules) is None
    assert b.settings_pending()
    b.check_live_rules()
    assert b.cfg.max_buy_price == 0.7 and b.settings.max_buy_price == 0.7
    assert abs(b.cfg.jump_threshold - 0.05) < 1e-9 and abs(cp_guard.threshold - 0.05) < 1e-9
    assert b.cfg.hedge_cooldown_s == 600
    assert b.cfg.block_events is False
    assert b.last_scan == 0.0                       # picks again with the new filters
    assert not b.settings_pending()
    ev = [json.loads(l) for l in (b.cfg.state_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "rules_changed" and "max_buy_price" in e for e in ev)


def test_bad_rules_file_is_logged_not_applied(tmp_path, monkeypatch):
    b, _ = live_bot(tmp_path, monkeypatch)
    before = b.cfg.max_buy_price
    (b.cfg.state_dir / "live_rules.json").write_text(json.dumps({"env": {"MAX_BUY_PRICE": "abc"}}))
    b.check_live_rules()
    assert b.cfg.max_buy_price == before
    ev = [json.loads(l) for l in (b.cfg.state_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["event"] == "settings_error" for e in ev)


def test_app_icon_draws_every_design(tmp_path):
    pytest.importorskip("PIL")
    import app_icon
    for name in app_icon.DESIGNS:
        assert app_icon.image(32, name).size == (32, 32)
    app_icon.write_ico(str(tmp_path / "a.ico"))
    assert os.path.getsize(tmp_path / "a.ico") > 0
