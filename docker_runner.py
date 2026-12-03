"""Run the Live tab's bot in Docker, behind Mullvad (Gluetun), instead of as a local process.

Turned on by putting the Mullvad WireGuard key in .env (LIVE_IN_DOCKER=false turns it off). The panel keeps working as before: the container
writes its files to live\\ next to the panel (live\\state\\..., live\\state_console.log), and
Pause / Stop / Kill switch / settings changes go through the same files in live\\state\\.
Only starting the bot, and the one-off kill-switch process, go through `docker compose`.

docker-compose.yml, the Dockerfile and the bot's source travel inside the exe (see build_exe.py)
and are unpacked to docker\\ next to it, so the image always matches the panel's version.
"""
import json
import os
import shutil
import subprocess
import threading
import time

CONTAINER = "rewards-live"             # container_name in docker-compose.yml
SERVICE = "live"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
ON = ("1", "true", "yes", "on")


def wanted(env, key):
    """Should this tab's bot run in Docker? Only the Live tab: on once the Mullvad key is in .env
    (or LIVE_IN_DOCKER=true), off with LIVE_IN_DOCKER=false."""
    if key != "live":
        return False
    flag = str(env.get("LIVE_IN_DOCKER", "")).strip().lower()
    if flag:
        return flag in ON
    return bool(str(env.get("MULLVAD_WG_PRIVATE_KEY", "")).strip())


def docker_exe():
    """docker.exe: on PATH, or where Docker Desktop installs it (PATH may not be updated yet
    in a panel that was open during the install)."""
    found = shutil.which("docker")
    if found:
        return found
    if os.name == "nt":
        guess = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                             "Docker", "Docker", "resources", "bin", "docker.exe")
        if os.path.exists(guess):
            return guess
    return None


def engine_up():
    """Is the Docker engine answering?"""
    exe = docker_exe()
    if not exe:
        return False
    try:
        return subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                              timeout=20, creationflags=NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def desktop_exe():
    if os.name != "nt":
        return None
    path = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                        "Docker", "Docker", "Docker Desktop.exe")
    return path if os.path.exists(path) else None


def ensure_engine(log=None, wait_s=240):
    """Open Docker Desktop if its engine isn't running, and wait for it. Error text or None."""
    if not docker_exe():
        return ("Docker isn't installed. Install Docker Desktop "
                "(https://docs.docker.com/desktop/setup/install/windows-install/), "
                "or set LIVE_IN_DOCKER=false in .env.")
    if engine_up():
        return None
    app = desktop_exe()
    if not app:
        return "The Docker engine isn't running. Start Docker Desktop (or the docker service) and press Start again."
    if log is not None:
        log.write("Docker Desktop isn't running: opening it and waiting for the engine...\n")
        log.flush()
    try:
        subprocess.Popen([app], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True,
                         creationflags=0x00000008 | 0x00000200)    # DETACHED_PROCESS | NEW_PROCESS_GROUP
    except OSError as e:
        return f"Could not open Docker Desktop: {e!r}"
    end = time.time() + wait_s
    while time.time() < end:
        time.sleep(3)
        if engine_up():
            if log is not None:
                log.write("Docker engine is up.\n")
                log.flush()
            return None
    return (f"Opened Docker Desktop, but its engine wasn't ready after {wait_s // 60} minutes. "
            "Wait until Docker Desktop says it is running, then press Start again.")


def compose_dir(base_dir, bundle_dir, frozen):
    """Folder holding docker-compose.yml: the source folder, or docker\\ unpacked from the exe."""
    if not frozen:
        return base_dir
    src = os.path.join(bundle_dir, "docker_src")
    dest = os.path.join(base_dir, "docker")
    shutil.copytree(src, dest, dirs_exist_ok=True)
    return dest


def compose(base_dir, bundle_dir, frozen, *args):
    """(argv, cwd, env) for `docker compose <args>` with this folder's .env and live\\."""
    cwd = compose_dir(base_dir, bundle_dir, frozen)
    env = dict(os.environ, BOT_HOME=base_dir)
    for k in ("PYINSTALLER_RESET_ENVIRONMENT", "_MEIPASS2", "_PYI_APPLICATION_HOME_DIR"):
        env.pop(k, None)
    argv = [docker_exe() or "docker", "compose", "--env-file", os.path.join(base_dir, ".env"),
            "-f", os.path.join(cwd, "docker-compose.yml")] + list(args)
    return argv, cwd, env


def write_panel_env(live_dir, settings):
    """The panel's settings for the bot (what it would put in a local bot's environment).
    STATE_DIR is left out: inside the container it is /app/live/state."""
    os.makedirs(live_dir, exist_ok=True)
    lines = [f"{k}={v}" for k, v in settings.items()
             if k != "STATE_DIR" and v is not None and "\n" not in str(v)]
    with open(os.path.join(live_dir, "panel.env"), "w", encoding="utf-8") as f:
        f.write("# Written by the control panel on each Start (Docker mode). Don't edit.\n")
        f.write("\n".join(lines) + "\n")


def _run(argv, cwd, env, log, timeout):
    try:
        r = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NO_WINDOW,
                           text=True, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return f"`docker compose` took more than {timeout // 60} minutes (see Open log)."
    except OSError as e:
        return f"Could not run docker: {e!r}"
    if log is not None:
        log.write(r.stdout)
        log.flush()
    if r.returncode != 0:
        tail = [ln for ln in r.stdout.splitlines() if ln.strip()][-6:]
        hint = ""
        if "dependency failed" in r.stdout or "unhealthy" in r.stdout:
            hint = ("\n\nThe VPN didn't come up: check MULLVAD_WG_PRIVATE_KEY, MULLVAD_WG_ADDRESSES and "
                    "MULLVAD_COUNTRIES in .env (`docker logs rewards-vpn` says more).")
        elif "daemon" in r.stdout.lower() or "pipe" in r.stdout.lower():
            hint = "\n\nIs Docker Desktop running?"
        return "docker compose failed:\n" + "\n".join(tail) + hint
    return None


def start(base_dir, bundle_dir, frozen, settings, log_path, header, status_path, status):
    """Build the image if needed and start Gluetun + the live bot. Returns an error text or None.
    Slow the first time (image build), so call it from a thread."""
    live_dir = os.path.dirname(log_path)
    write_panel_env(live_dir, settings)
    os.makedirs(os.path.dirname(status_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(header)
        log.write("Starting in Docker behind Mullvad: docker compose up -d --build live\n")
        log.flush()
        with open(status_path, "w", encoding="utf-8") as f:
            json.dump(status, f)
        err = ensure_engine(log)
        if err:
            return err
        try:
            argv, cwd, env = compose(base_dir, bundle_dir, frozen,
                                     "up", "-d", "--build", "--force-recreate", SERVICE)
        except OSError as e:
            return f"Could not unpack the Docker files: {e!r}"
        return _run(argv, cwd, env, log, 1200)


def stop_container(base_dir, bundle_dir, frozen):
    """docker stop: the bot gets SIGTERM, cancels its orders and exits (30 s allowed)."""
    try:
        argv, cwd, env = compose(base_dir, bundle_dir, frozen, "stop", SERVICE)
    except OSError as e:
        return repr(e)
    return _run(argv, cwd, env, None, 120)


def kill(base_dir, bundle_dir, frozen, settings, log_path):
    """Start the one-off kill-switch process (cancel all, sell every position) in a container,
    so it too goes through the VPN. Returns the Popen."""
    write_panel_env(os.path.dirname(log_path), settings)
    with open(log_path, "a", encoding="utf-8") as log:
        err = ensure_engine(log)
    if err:
        raise OSError(err)
    argv, cwd, env = compose(base_dir, bundle_dir, frozen, "run", "--rm",
                             "-e", "KILL_SWITCH=1", "-e", "MODE=", "-e", "DRY_RUN=false", SERVICE, "kill")
    with open(log_path, "a", encoding="utf-8") as log:
        return subprocess.Popen(argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


class Watcher:
    """Is the live container running? Asked of docker in a thread every few seconds, so the
    panel's 1-second refresh never waits on it."""

    def __init__(self, every=5.0):
        self.every = every
        self.running = None              # None until the first answer
        self.checked = 0.0
        self.busy = False

    def alive(self, status):
        if not self.busy and time.time() - self.checked >= self.every:
            self.busy = True
            threading.Thread(target=self._check, daemon=True).start()
        if self.running is None:         # no answer yet: trust a fresh status file
            return time.time() - float(status.get("updated", 0) or 0) < 120
        return self.running

    def _check(self):
        try:
            r = subprocess.run([docker_exe() or "docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                               capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW)
            self.running = r.returncode == 0 and r.stdout.strip() == "true"
        except (OSError, subprocess.SubprocessError):
            self.running = False
        self.checked = time.time()
        self.busy = False
