"""v1.48: young markets get a prior in the fill-loss score; markets under MIN_AGE_H (12 h) are skipped."""
import datetime as dt

import pytest

from rewards_bot import config as config_mod, scanner
from test_scanner import market, cfg, NOW


def test_blend_rate_starts_at_the_prior_and_moves_to_the_market():
    assert scanner.blend_rate(0, 0) == pytest.approx(10 * 24 / 25)        # brand new: ~the prior
    assert scanner.blend_rate(0, 4) == pytest.approx(10 / 28 * 24)        # 4 h, no sells: still 8.6/day
    assert scanner.blend_rate(0, 72) == pytest.approx(2.5)                # 72 h quiet: 2.5/day
    assert scanner.blend_rate(60, 72) == pytest.approx(17.5)              # 20/day seen: 75% own data
    assert scanner.blend_rate(0, 0.2) == scanner.blend_rate(0, 1)         # at least 1 h of history


def test_a_four_hour_market_is_not_divided_by_six_hours(monkeypatch):
    scanner._LOSS_CACHE.clear()
    monkeypatch.setattr(scanner.pm, "recent_trades", lambda cid, since, max_pages=10: [
        {"token_id": "Y", "side": "SELL", "size": 10, "timestamp": 999_000}] * 4)
    s = scanner.sells_per_day("c", "Y", age_h=4, now=1_000_000)
    assert s["hours"] == 4 and s["YES"] == pytest.approx((4 + 10) / (4 + 24) * 24)


def created(hours_ago):
    return (NOW - dt.timedelta(hours=hours_ago)).isoformat()


def test_min_age_skips_new_markets():
    c = cfg()
    assert c.min_age_h == 12
    assert scanner.prefilter(market(created_at=created(5)), c, NOW) == scanner.TOO_NEW
    assert scanner.prefilter(market(created_at=created(13)), c, NOW) is None
    assert scanner.prefilter(market(), c, NOW) is None                    # age unknown: not skipped
    c.min_age_h = 0
    assert scanner.prefilter(market(created_at=created(5)), c, NOW) is None


def test_config_and_panel_rule(monkeypatch, tmp_path):
    (tmp_path / "markets.json").write_text('{"markets": []}')
    monkeypatch.setenv("MIN_AGE_H", "24")
    assert config_mod.load(str(tmp_path / "markets.json")).min_age_h == 24
    cp = pytest.importorskip("control_panel")
    rules = cp.rule_defaults()
    assert cp.rules_env(rules)["MIN_AGE_H"] == "12"
    rules["MIN_AGE_H"]["on"] = False
    assert cp.rules_env(rules)["MIN_AGE_H"] == "0"
