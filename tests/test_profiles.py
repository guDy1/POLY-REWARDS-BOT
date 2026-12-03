"""The panel runs several bots (tabs); each must only see and stop its own process."""
import os

import pytest

cp = pytest.importorskip("control_panel")


def exe(*words):
    path = os.path.join(cp.BASE_DIR, "PolyRewardsBot.exe")
    return " ".join([f'"{path}"', *words])


def test_bot_key():
    assert cp.bot_key(exe("--run-bot")) == cp.MAIN_KEY
    assert cp.bot_key(exe("--run-bot", "--bot", "500")) == "500"
    assert cp.bot_key("python -m rewards_bot.bot run --bot 500") == "500"


def test_each_profile_owns_only_its_bot(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", True)
    main, big = cp.PROFILES[:2]
    assert main.owns(exe("--run-bot")) and not big.owns(exe("--run-bot"))
    assert big.owns(exe("--run-bot", "--bot", "500")) and not main.owns(exe("--run-bot", "--bot", "500"))


def test_bots_from_other_folders_are_ignored(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", True)
    main, big = cp.PROFILES[:2]
    # the pre-1.4 paper-500 folder had its own copy of the exe
    other = '"' + os.path.join(cp.BASE_DIR, "paper-500", "PolyRewardsBot.exe") + '" --run-bot'
    assert not main.owns(other) and not big.owns(other)
    elsewhere = os.path.join(os.path.dirname(cp.BASE_DIR), "POLY COPY", "bot")
    assert not main.owns(f'"{elsewhere}{os.sep}PolyRewardsBot.exe" --run-bot')
    assert not main.owns("python -m rewards_bot.bot run")          # exe panel: not ours


def test_source_panel_owns_its_venv(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", False)
    venv_py = os.path.join(cp.BASE_DIR, ".venv", "bin", "python")
    assert cp.PROFILES[0].owns(f"{venv_py} -u -m rewards_bot.bot run")
    assert cp.PROFILES[1].owns(f"{venv_py} -u -m rewards_bot.bot run --bot 500")
    assert cp.PROFILES[0].owns("python -m rewards_bot.bot run")     # start_paper.bat


def test_500_settings(monkeypatch):
    monkeypatch.setattr(cp, "read_env", lambda: {"BOT500_MAX_MARKETS": "15", "BANKROLL": "100"})
    main, big = cp.PROFILES[:2]
    env = big.settings()
    assert env["BANKROLL"] == "500" and env["MAX_LOSS"] == "50" and env["MAX_MARKETS"] == "15"
    assert env["STATE_DIR"] == big.state_dir != main.state_dir
    assert main.settings() == {}
    assert big.setting("BANKROLL", 100) == 500 and main.setting("BANKROLL", 1) == 100
    assert "Live (REAL MONEY)" not in big.modes


def test_only_the_live_tab_trades_live():
    live = [p.key for p in cp.PROFILES if "Live (REAL MONEY)" in p.modes]
    assert live == ["live"]
    p = cp.profile_by_key("live")
    assert p.sizable and p.settings()["STATE_DIR"] == p.state_dir


def test_bankroll_choice_scales_the_settings():
    p = cp.profile_by_key("live")
    try:
        p.chosen = {k.upper(): f"{v:g}" for k, v in cp.live_sizing(25).items()}
        env = p.settings()
        assert (env["BANKROLL"], env["RESERVE"], env["MAX_MARKETS"], env["MAX_MARKET_USD"],
                env["MAX_LOSS"]) == ("25", "1", "4", "6", "2.5")
        p.chosen = {k.upper(): f"{v:g}" for k, v in cp.live_sizing(100).items()}
        env = p.settings()
        assert (env["RESERVE"], env["MAX_MARKET_USD"], env["MAX_LOSS"]) == ("4", "24", "10")
        p.chosen = {"BANKROLL": "all", "MAX_MARKETS": "4"}
        assert "whole account balance" in p.summary()
    finally:
        p.chosen = {}


def test_panel_and_bot_size_the_same_way():
    from rewards_bot import config
    for amount in (5, 25, 37.5, 500):
        assert cp.live_sizing(amount) == config.live_sizing(amount)
