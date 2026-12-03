"""Live mode must refuse to trade where Polymarket's own location check says no."""
import json

import pytest

from rewards_bot import bot as bot_mod
from rewards_bot import config as config_mod
from rewards_bot import polymarket as pm


def live_cfg(tmp_path):
    return config_mod.Config(dry_run=False, paper=False, private_key="0x" + "1" * 64,
                             funder="0x" + "2" * 40, signature_type=2, bankroll=40, state_dir=tmp_path)


def test_blocked_location_refuses_before_any_client(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": True, "country": "BR", "region": "SP",
                                                 "ip": "203.0.113.9"})
    made = []
    monkeypatch.setattr(pm, "make_client", lambda cfg: made.append(1))
    with pytest.raises(SystemExit, match="does not accept orders from this location"):
        bot_mod.Bot(live_cfg(tmp_path))
    assert not made                                  # never even signs in
    status = json.loads((tmp_path / "bot_status.json").read_text())
    assert status["state"] == "crashed" and "BR-SP" in status["error"]
    log = (tmp_path / "events.jsonl").read_text()
    assert "203.0.113.9" not in log and "1111" not in log   # no IP, no key in the log


def test_failed_check_also_refuses(tmp_path, monkeypatch):
    def boom():
        raise RuntimeError("network down")
    monkeypatch.setattr(pm, "geoblock", boom)
    with pytest.raises(SystemExit, match="Not starting live"):
        bot_mod.Bot(live_cfg(tmp_path))


class FakeClient:
    def __init__(self):
        self.cancelled = 0

    def cancel_all(self):
        self.cancelled += 1


def test_allowed_location_starts_and_later_block_stops(tmp_path, monkeypatch):
    answers = [{"blocked": False, "country": "PT", "region": ""}]
    monkeypatch.setattr(pm, "geoblock", lambda: answers[-1])
    client = FakeClient()
    monkeypatch.setattr(pm, "make_client", lambda cfg: client)
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 40.0)
    b = bot_mod.Bot(live_cfg(tmp_path))
    assert b.client is client and b.live_region_gate()
    answers.append({"blocked": True, "country": "BR", "region": "SP"})
    b.last_region = 0                                # check is due
    assert not b.live_region_gate()
    assert client.cancelled == 1 and not b.running


def test_empty_wallet_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: FakeClient())
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 0.0)
    with pytest.raises(SystemExit, match="with every SIGNATURE_TYPE"):
        bot_mod.Bot(live_cfg(tmp_path))


class SigClient(FakeClient):
    def __init__(self, sig):
        super().__init__()
        self.sig = sig
        self.synced = 0

    def update_balance_allowance(self, params):
        self.synced += 1


def test_wrong_signature_type_is_detected(tmp_path, monkeypatch):
    """The money sits in the wallet Polymarket derives for type 3; .env says 2."""
    monkeypatch.setattr(pm, "geoblock", lambda: {"blocked": False, "country": "PT"})
    monkeypatch.setattr(pm, "make_client", lambda cfg: SigClient(cfg.signature_type))
    monkeypatch.setattr(bot_mod.Bot, "cash", lambda self: 24.98 if self.client.sig == 3 else 0.0)
    b = bot_mod.Bot(live_cfg(tmp_path))                  # live_cfg uses signature_type=2
    assert b.cfg.signature_type == 3 and b.client.sig == 3
    log = (tmp_path / "events.jsonl").read_text()
    assert "signature_type_detected" in log and '"cash": 24.98' in log
