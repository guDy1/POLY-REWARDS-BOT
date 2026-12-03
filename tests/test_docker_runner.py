import os

import docker_runner as dr


def test_only_the_live_tab_and_only_when_asked():
    assert not dr.wanted({}, "live")
    assert dr.wanted({"MULLVAD_WG_PRIVATE_KEY": "abc"}, "live")
    assert not dr.wanted({"MULLVAD_WG_PRIVATE_KEY": "abc"}, "paper")
    assert not dr.wanted({"MULLVAD_WG_PRIVATE_KEY": "abc", "LIVE_IN_DOCKER": "false"}, "live")
    assert dr.wanted({"LIVE_IN_DOCKER": "true"}, "live")


def test_panel_env_drops_the_host_state_dir(tmp_path):
    dr.write_panel_env(str(tmp_path), {"BANKROLL": "all", "STATE_DIR": r"C:\x\live\state",
                                       "STOP_LOSS": "10%", "RUN_FOR_S": "0"})
    text = (tmp_path / "panel.env").read_text()
    assert "BANKROLL=all" in text and "STOP_LOSS=10%" in text and "RUN_FOR_S=0" in text
    assert "STATE_DIR" not in text


def test_compose_uses_this_folders_env_and_files(tmp_path):
    argv, cwd, env = dr.compose(str(tmp_path), "unused", False, "up", "-d", "live")
    assert os.path.basename(argv[0]).startswith("docker") and argv[1] == "compose"
    assert argv[argv.index("--env-file") + 1] == os.path.join(str(tmp_path), ".env")
    assert argv[-3:] == ["up", "-d", "live"]
    assert env["BOT_HOME"] == str(tmp_path) and cwd == str(tmp_path)


def test_frozen_unpacks_the_bundled_files(tmp_path):
    bundle = tmp_path / "bundle" / "docker_src"
    (bundle / "rewards_bot").mkdir(parents=True)
    (bundle / "docker-compose.yml").write_text("services: {}\n")
    (bundle / "rewards_bot" / "bot.py").write_text("")
    base = tmp_path / "app"
    base.mkdir()
    argv, cwd, _ = dr.compose(str(base), str(tmp_path / "bundle"), True, "ps")
    assert cwd == str(base / "docker")
    assert (base / "docker" / "docker-compose.yml").exists()
    assert (base / "docker" / "rewards_bot" / "bot.py").exists()


def test_watcher_trusts_a_fresh_status_until_docker_answers():
    import time
    w = dr.Watcher(every=1e9)
    w.checked = time.time()              # no background check in this test
    assert w.alive({"updated": time.time()})
    assert not w.alive({"updated": time.time() - 600})
    w.running = False
    assert not w.alive({"updated": time.time()})


def test_engine_down_without_docker_desktop_says_so(monkeypatch):
    monkeypatch.setattr(dr, "docker_exe", lambda: "docker")
    monkeypatch.setattr(dr, "engine_up", lambda: False)
    monkeypatch.setattr(dr, "desktop_exe", lambda: None)
    assert "isn't running" in dr.ensure_engine()


def test_engine_opens_docker_desktop_and_waits(monkeypatch):
    answers = iter([False, False, True])
    opened = []
    monkeypatch.setattr(dr, "docker_exe", lambda: "docker")
    monkeypatch.setattr(dr, "engine_up", lambda: next(answers))
    monkeypatch.setattr(dr, "desktop_exe", lambda: "Docker Desktop.exe")
    monkeypatch.setattr(dr.subprocess, "Popen", lambda args, **kw: opened.append(args))
    monkeypatch.setattr(dr.time, "sleep", lambda s: None)
    assert dr.ensure_engine() is None
    assert opened == [["Docker Desktop.exe"]]


def test_no_docker_installed(monkeypatch):
    monkeypatch.setattr(dr, "docker_exe", lambda: None)
    assert "isn't installed" in dr.ensure_engine()
