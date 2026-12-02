#!/usr/bin/env python3
"""
Updater -- brings this folder up to date with the latest code on GitHub (main branch).

Double-click "Update.bat", press "Update…" in the control panel, or run:  python updater.py

What it does:
  1. Downloads the latest main branch of the repo (guDy1/POLY-COPY by default).
       * with git, if git is installed (the first time, Git for Windows opens a GitHub sign-in
         window because the repo is private), otherwise
       * as a zip from the GitHub API, using GITHUB_TOKEN from .env (a fine-grained token with
         read-only "Contents" access to this repo).
  2. Compares every file with the one in this folder and copies over the new and changed ones.
     Each file it replaces is first backed up to update_backup/<date>/.
  3. Never touches your settings and data: .env, state/, state_archive/, update_backup/, .venv/
     and log files.
  4. While a bot is running it leaves existing .bat files alone (Windows reads a running .bat from disk
     line by line, so changing it can break the running window) and does not reinstall packages.
     New .bat files are still added. Python files are safe to replace: a running bot keeps using the code it started with, and
     the new code is used from its next start.

Uses only the Python standard library.
"""
import filecmp
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = "guDy1/POLY-COPY"
BRANCH = "main"                                   # override with UPDATE_BRANCH in .env
VERSION_FILE = os.path.join(BASE_DIR, ".installed_version")
BACKUP_DIR = os.path.join(BASE_DIR, "update_backup")
WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if WINDOWS else 0

# Never written by the updater (relative paths, "/" separators).
PROTECTED_DIRS = ("state/", "state_archive/", "update_backup/", ".venv/", "venv/", ".git/")
PROTECTED_FILES = (".env", ".installed_version")


class UpdateError(Exception):
    pass


def read_env():
    env = {}
    try:
        with open(os.path.join(BASE_DIR, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def setting(name, default=""):
    return os.environ.get(name) or read_env().get(name) or default


def is_protected(rel):
    rel = rel.replace("\\", "/")
    name = rel.rsplit("/", 1)[-1]
    if rel in PROTECTED_FILES or (name.startswith(".env") and name != ".env.example"):
        return True
    if any(rel.startswith(d) for d in PROTECTED_DIRS):
        return True
    return name.endswith(".log") or name.endswith(".pyc") or "/__pycache__/" in "/" + rel


def installed_version():
    try:
        with open(VERSION_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


# ---------------------------- download ---------------------------------------
def have_git():
    return shutil.which("git") is not None


def branch():
    return setting("UPDATE_BRANCH", BRANCH)


def fetch_with_git(repo, dest, log):
    url = f"https://github.com/{repo}.git"
    log(f"Downloading {repo} ({branch()}) with git...")
    r = subprocess.run(["git", "clone", "--depth", "1", "--branch", branch(), "--quiet", url, dest],
                       capture_output=True, text=True, timeout=600, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise UpdateError("git could not download the repo:\n" + (r.stderr or r.stdout).strip())
    sha = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"], capture_output=True, text=True,
                         creationflags=NO_WINDOW).stdout.strip()
    shutil.rmtree(os.path.join(dest, ".git"), ignore_errors=True)
    return sha


def _get(url, token, accept):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "poly-copy-updater",
                                               "X-GitHub-Api-Version": "2022-11-28",
                                               **({"Authorization": f"Bearer {token}"}
                                                  if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            raise UpdateError(
                f"GitHub refused the download (HTTP {e.code}). The repo is private: install Git for "
                "Windows (git-scm.com) and sign in when it asks, or put a GitHub token with read "
                "access to the repo in .env as GITHUB_TOKEN=...") from None
        raise UpdateError(f"GitHub download failed: HTTP {e.code}") from None
    except OSError as e:
        raise UpdateError(f"Could not reach GitHub: {e}") from None


def fetch_with_zip(repo, dest, log):
    token = setting("GITHUB_TOKEN")
    log(f"Downloading {repo} ({branch()}) as a zip from GitHub...")
    sha = _get(f"https://api.github.com/repos/{repo}/commits/{branch()}", token,
               "application/vnd.github.sha").decode().strip()
    data = _get(f"https://api.github.com/repos/{repo}/zipball/{sha}", token,
                "application/vnd.github+json")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            parts = info.filename.split("/", 1)          # drop the "owner-repo-sha/" folder
            if len(parts) < 2 or not parts[1] or info.is_dir():
                continue
            target = os.path.normpath(os.path.join(dest, parts[1]))
            if not target.startswith(os.path.normpath(dest) + os.sep):
                continue                                  # ignore anything trying to escape
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    return sha


def fetch(dest, log=print):
    repo = setting("UPDATE_REPO", DEFAULT_REPO)
    if have_git() and not setting("GITHUB_TOKEN"):
        return fetch_with_git(repo, dest, log)
    return fetch_with_zip(repo, dest, log)


# ---------------------------- compare & apply --------------------------------
def plan(src):
    """[(relpath, "new" | "changed")] for every file that differs from this folder."""
    out = []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, src).replace("\\", "/")
            if is_protected(rel):
                continue
            here = os.path.join(BASE_DIR, rel)
            if not os.path.exists(here):
                out.append((rel, "new"))
            elif not filecmp.cmp(full, here, shallow=False):
                out.append((rel, "changed"))
    return sorted(out)


def apply(src, changes, bot_running, log=print):
    """Copy the planned files. Returns (updated, skipped) lists of relpaths."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    updated, skipped = [], []
    for rel, kind in changes:
        if (bot_running and kind == "changed" and rel.lower().endswith((".bat", ".cmd"))) or \
                (os.environ.get("UPDATER_FROM_BAT") and rel.lower() == "update.bat"):
            skipped.append(rel)
            continue
        here = os.path.join(BASE_DIR, rel)
        if kind == "changed":
            backup = os.path.join(BACKUP_DIR, stamp, rel)
            os.makedirs(os.path.dirname(backup), exist_ok=True)
            shutil.copy2(here, backup)
        os.makedirs(os.path.dirname(here) or BASE_DIR, exist_ok=True)
        tmp = here + ".updating"
        shutil.copyfile(os.path.join(src, rel), tmp)
        os.replace(tmp, here)
        updated.append(rel)
    return updated, skipped


def install_requirements(log=print):
    exe = None
    for p in (os.path.join(BASE_DIR, ".venv", "Scripts", "python.exe"),
              os.path.join(BASE_DIR, ".venv", "bin", "python")):
        if os.path.exists(p):
            exe = p
    if not exe:
        return "no .venv found; run start_paper.bat once to create it"
    log("requirements.txt changed: installing packages...")
    r = subprocess.run([exe, "-m", "pip", "install", "-q", "-r", "requirements.txt"], cwd=BASE_DIR,
                       capture_output=True, text=True, timeout=900, creationflags=NO_WINDOW)
    return "packages installed" if r.returncode == 0 else (
        "pip failed (the live trading packages need Python 3.11-3.13; paper mode only needs "
        "requests and python-dotenv, which the panel installs on Start): " + r.stderr.strip()[-300:])


def bot_is_running():
    """True if any python process is running `rewards_bot.bot run`."""
    try:
        if WINDOWS:
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                   "ForEach-Object { $_.CommandLine }"]
        else:
            cmd = ["ps", "-eo", "args="]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                             creationflags=NO_WINDOW).stdout
    except Exception:
        return True          # can't tell: be careful and treat it as running
    return any("rewards_bot" in line and " run" in line for line in out.splitlines())


def update(log=print, confirm=None, bot_running=None):
    """Run a full update. `confirm(changes) -> bool` is asked before anything is written.

    Returns a dict summary: {"status": "up_to_date" | "updated" | "cancelled", ...}.
    """
    if bot_running is None:
        bot_running = bot_is_running()
    with tempfile.TemporaryDirectory(prefix="poly-update-") as tmp:
        src = os.path.join(tmp, "repo")
        sha = fetch(src, log)
        changes = plan(src)
        if not changes:
            with open(VERSION_FILE, "w", encoding="utf-8") as f:
                f.write(sha)
            return {"status": "up_to_date", "sha": sha}
        if confirm is not None and not confirm(changes):
            return {"status": "cancelled", "sha": sha, "changes": changes}
        updated, skipped = apply(src, changes, bot_running, log)
        pip = None
        if "requirements.txt" in updated:
            pip = "skipped while the bot is running" if bot_running else install_requirements(log)
        if not skipped:
            with open(VERSION_FILE, "w", encoding="utf-8") as f:
                f.write(sha)
        return {"status": "updated", "sha": sha, "updated": updated, "skipped": skipped,
                "pip": pip, "bot_running": bot_running}


def summary_text(res):
    if res["status"] == "up_to_date":
        return f"Already up to date (version {res['sha'][:7]})."
    if res["status"] == "cancelled":
        return "Update cancelled. Nothing was changed."
    lines = [f"Updated to version {res['sha'][:7]}: {len(res['updated'])} file(s)."]
    lines += [f"  - {r}" for r in res["updated"]]
    if res["skipped"]:
        lines.append("Left for later because the bot is running (update again after stopping it):")
        lines += [f"  - {r}" for r in res["skipped"]]
    if res.get("pip"):
        lines.append(f"Packages: {res['pip']}")
    if any(r.endswith(".py") for r in res["updated"]):
        lines.append("A running bot keeps its old code until it is restarted; "
                     "the new code is used from its next start.")
    lines.append("Replaced files were backed up in update_backup\\.")
    return "\n".join(lines)


def main():
    def confirm(changes):
        print("\nFiles to update:")
        for rel, kind in changes:
            print(f"  {kind:8} {rel}")
        if "--yes" in sys.argv:
            return True
        return input("\nApply these updates? [y/N] ").strip().lower() in ("y", "yes")

    try:
        res = update(confirm=confirm)
    except UpdateError as e:
        print(f"\nUpdate failed: {e}")
        return 1
    print("\n" + summary_text(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
