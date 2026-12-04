"""Rewards are read every minute (UTC days) and logged only when they change; reward payouts to the
wallet are noted and kept out of the stop-loss."""
import json

from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import history


class FakeClient:
    def __init__(self):
        self.value = 1.0

    def get_total_earnings_for_user_for_day(self, day):
        return [{"date": day, "earnings": self.value}]


def events(tmp_path, kind):
    path = tmp_path / "events.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines() if f'"event": "{kind}"' in x] \
        if path.exists() else []


def test_rewards_logged_only_when_they_change(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path))
    b.client = FakeClient()
    monkeypatch.setattr(history, "fetch_reward_payouts", lambda addr: [])
    b.log_rewards()
    b.log_rewards()
    assert len(events(tmp_path, "rewards")) == 2           # yesterday + today, once
    b.client.value = 1.5
    b.log_rewards()
    assert len(events(tmp_path, "rewards")) == 4
    assert bot_mod.REWARDS_EVERY_S == 60


def test_payouts_since_the_baseline_are_noted_once(tmp_path, monkeypatch):
    b = bot_mod.Bot(config_mod.Config(dry_run=True, auto_markets=False, state_dir=tmp_path,
                                      funder="0xabc"))
    b.state.data["started"] = "2026-12-03T23:46:59Z"
    rows = [{"type": "REWARD", "usdc_size": 3.8449, "timestamp": 1796342412, "transaction_hash": "0x1"},
            {"type": "REWARD", "usdc_size": 2.0, "timestamp": 1796256000, "transaction_hash": "0x0"}]
    monkeypatch.setattr(history, "fetch_reward_payouts", lambda addr: rows)
    b.check_payouts()
    b.check_payouts()
    assert b.payouts == {"0x1": 3.8449}                    # the older payout was before the baseline
    assert len(events(tmp_path, "payout")) == 1
