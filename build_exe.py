#!/usr/bin/env python3
"""Build PolyRewardsBot.exe (the control panel + the bot in one file) with PyInstaller.

    pip install -r requirements.txt pyinstaller
    python build_exe.py

The GitHub workflow .github/workflows/build-exe.yml runs this on every push to main and publishes
the exe as a numbered release (v1.0, v1.1, ...), which the panel's Update button downloads.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    os.chdir(HERE)
    sha = os.environ.get("GITHUB_SHA") or subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    version = os.environ.get("APP_VERSION", "dev")       # set by the workflow: 1.0, 1.1, ...
    with open("build_version.txt", "w", encoding="utf-8") as f:
        f.write(f"{version}\n{sha}\n")
    sep = os.pathsep
    icon = []
    try:                                                # v1.62: the app icon (app_icon.py)
        import app_icon
        app_icon.write_ico("app_icon.ico")
        icon = ["--icon", "app_icon.ico"]
    except Exception as e:
        print("no icon:", e)
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
            "--windowed", "--name", "PolyRewardsBot",
            "--add-data", f"markets.json{sep}.",
            "--add-data", f"build_version.txt{sep}.",
            # Live tab in Docker behind Mullvad: the panel unpacks these to docker\ (docker_runner.py)
            "--add-data", f"Dockerfile{sep}docker_src",
            "--add-data", f"docker-compose.yml{sep}docker_src",
            "--add-data", f"requirements.txt{sep}docker_src",
            # the bot in the container reports this version, so the panel doesn't warn it is old
            "--add-data", f"build_version.txt{sep}docker_src",
            "--add-data", f"markets.json{sep}docker_src",
            "--add-data", f"rewards_bot{sep}docker_src/rewards_bot",
            "--hidden-import", "updater",
            "--hidden-import", "app_icon",
            "--hidden-import", "pystray._win32",
            *icon,
            "--collect-submodules", "rewards_bot",
            "--collect-submodules", "py_clob_client_v2",
            "--collect-all", "eth_account",
            "control_panel.py"]
    subprocess.run(args, check=True)
    print("built", os.path.join("dist", "PolyRewardsBot.exe" if os.name == "nt" else "PolyRewardsBot"))


if __name__ == "__main__":
    main()
