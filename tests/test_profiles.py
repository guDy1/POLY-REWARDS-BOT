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
    main, big = cp.OLD_PROFILES
    live, paper = cp.PROFILES
    assert main.owns(exe("--run-bot")) and not big.owns(exe("--run-bot"))
    assert big.owns(exe("--run-bot", "--bot", "500")) and not main.owns(exe("--run-bot", "--bot", "500"))
    assert live.owns(exe("--run-bot", "--bot", "live")) and not paper.owns(exe("--run-bot", "--bot", "live"))
    assert paper.owns(exe("--run-bot", "--bot", "paper")) and not live.owns(exe("--run-bot"))


def test_live_tab_comes_first_and_old_tabs_are_gone():
    assert [p.key for p in cp.PROFILES] == ["live", "paper"]
    assert cp.profile_by_key("500").title == "$500 bot"          # still found for a leftover bot
    assert cp.profile_by_key("500").state_dir.endswith(os.path.join("paper-500", "state"))


def test_bots_from_other_folders_are_ignored(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", True)
    main, big = cp.OLD_PROFILES
    # the pre-1.4 paper-500 folder had its own copy of the exe
    other = '"' + os.path.join(cp.BASE_DIR, "paper-500", "PolyRewardsBot.exe") + '" --run-bot'
    assert not main.owns(other) and not big.owns(other)
    elsewhere = os.path.join(os.path.dirname(cp.BASE_DIR), "POLY COPY", "bot")
    assert not main.owns(f'"{elsewhere}{os.sep}PolyRewardsBot.exe" --run-bot')
    assert not main.owns("python -m rewards_bot.bot run")          # exe panel: not ours


def test_source_panel_owns_its_venv(monkeypatch):
    monkeypatch.setattr(cp, "FROZEN", False)
    venv_py = os.path.join(cp.BASE_DIR, ".venv", "bin", "python")
    assert cp.OLD_PROFILES[0].owns(f"{venv_py} -u -m rewards_bot.bot run")
    assert cp.OLD_PROFILES[1].owns(f"{venv_py} -u -m rewards_bot.bot run --bot 500")
    assert cp.OLD_PROFILES[0].owns("python -m rewards_bot.bot run")     # start_paper.bat
    assert cp.PROFILES[1].owns(f"{venv_py} -u -m rewards_bot.bot run --bot paper")


def test_500_settings(monkeypatch):
    monkeypatch.setattr(cp, "read_env", lambda: {"BOT500_MAX_MARKETS": "15", "BANKROLL": "100"})
    main, big = cp.OLD_PROFILES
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


def test_live_tab_only_trades_live():
    assert cp.profile_by_key("live").modes == ["Live (REAL MONEY)"]


def test_stop_loss_can_be_typed():
    assert cp.stop_loss_usd("10%", 25) == 2.5
    assert cp.stop_loss_usd("$3", 25) == 3.0
    assert cp.stop_loss_usd("4,5", 25) == 4.5
    assert cp.stop_loss_usd("", 25) == 2.5
    assert cp.live_sizing(30, stop_loss="20%")["max_loss"] == 6.0
    p = cp.profile_by_key("live")
    try:
        p.chosen = {"BANKROLL": "all", "MAX_MARKETS": "4", "STOP_LOSS": "$3"}
        assert "stop-loss at -$3" in p.summary()
        p.chosen["STOP_LOSS"] = "15%"
        assert "stop-loss at -15%" in p.summary()
    finally:
        p.chosen = {}


def test_bot_process_keeps_the_panel_choice():
    """Before v1.14 the bot process put the tab defaults back over the choice, so
    "Whole balance" ran as the $25 default."""
    p = cp.profile_by_key("live")
    env = {"BANKROLL": "all", "STOP_LOSS": "$3"}
    cp.fill_env(p, env)
    assert env["BANKROLL"] == "all" and env["STOP_LOSS"] == "$3"
    assert env["MAX_MARKETS"] == "4" and env["STATE_DIR"] == p.state_dir


def test_panel_and_bot_stop_loss_agree():
    from rewards_bot import config
    for spec in ("10%", "$2", "7.5", "", "25%"):
        assert cp.stop_loss_usd(spec, 40) == config.stop_loss_usd(spec, 40)


def test_paid_rewards_are_summed():
    assert cp.paid_total([{"earnings": 0.12}, {"earnings": "0.08"}, {"x": 1}]) == pytest.approx(0.2)
    assert cp.paid_total({"data": [{"earnings": 1}]}) == 1
    assert cp.paid_total(None) == 0


def test_live_tab_checks_for_jumps_every_half_second():
    assert cp.profile_by_key("live").settings()["FAST_CHECK_S"] == "0.5"
    assert cp.profile_by_key("paper").settings()["FAST_CHECK_S"] == "0.5"   # same as live
    assert "FAST_CHECK_S" not in cp.profile_by_key("500").settings()


def test_paper_tab_mirrors_the_live_sizing():
    live, paper = cp.profile_by_key("live"), cp.profile_by_key("paper")
    assert paper.modes == ["Paper trading (no money)"] and paper.sizable
    assert paper.settings()["STATE_DIR"] != live.settings()["STATE_DIR"]
    try:
        for p in (live, paper):
            p.chosen = {k.upper(): f"{v:g}" for k, v in cp.live_sizing(30, stop_loss="$3").items()}
        drop = ("STATE_DIR",)
        assert {k: v for k, v in paper.settings().items() if k not in drop} == \
               {k: v for k, v in live.settings().items() if k not in drop}
    finally:
        live.chosen = paper.chosen = {}
