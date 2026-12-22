#!/usr/bin/env python3
"""
Rewards Bot Control Panel -- a window with Start / Pause / Stop buttons and a live view of the
liquidity-rewards bot (rewards_bot/), in the same style as the arbitrage scanner's panel.

Double-click "Bot Control Panel.bat" (Windows) or run:  python control_panel.py

* Start   launches `python -m rewards_bot.bot run` in the background (no console window) in the
          live mode (real money).
* Pause   cancels every open order and stops quoting, but keeps the bot running and the
          stop-loss watching the positions. Resume starts quoting again on the next cycle.
* Stop    asks the bot to shut down cleanly (in live mode it cancels all orders on the way out).

Closing this window does not have to stop the bot: it asks. Re-open the panel any time and it
finds the running bot again.

What it shows, refreshed every second from the files the bot writes in state/:
  - P&L cards: equity, trading P&L, estimated rewards, total, and how much stop-loss room is left
  - Markets: what the bot is doing in each market (quoting / skipped / paused), mid, position,
    our orders, estimated reward share and $/day
  - Fills, and an event log

Uses only the Python standard library (tkinter).
"""
import csv
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from datetime import datetime, timedelta, timezone
from tkinter import messagebox, ttk

import docker_runner

# Packaged as one PolyRewardsBot.exe (PyInstaller): the same exe is the panel, and with
# --run-bot it is the bot. Its data files live next to the exe.
FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
BUNDLE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
ENV_FILE = os.path.join(BASE_DIR, ".env")

WINDOWS = os.name == "nt"
NO_WINDOW = 0x08000000 if WINDOWS else 0          # CREATE_NO_WINDOW
LIVE_STATES = ("starting", "running", "paused", "stop_exit")
MAX_ROWS = 500
LOG_ROTATE_BYTES = 5 * 1024 * 1024
DURATIONS = {                                    # label -> seconds (0 = until Stop)
    "Until I press Stop": 0,
    "1 hour": 3600,
    "6 hours": 6 * 3600,
    "24 hours": 24 * 3600,
    "3 days": 3 * 86400,
    "7 days": 7 * 86400,
}
MODES = {                                        # label -> (MODE, DRY_RUN, short name)
    "Dry run (log only)": ("", "true", "dry"),
    "Live (REAL MONEY)": ("", "false", "live"),
}
MODE_NAMES = {"dry": "DRY RUN", "live": "LIVE"}
WHOLE_BALANCE = "Whole balance"


HIST_EVERY_S = 5            # Trade history, Fills and the cards reload this often (was 15 s)
TRADE_EVENTS = ("fill", "fill_seen", "hedge_sell", "kill_sell", "position_stop_sell", "manual_close", "exit_sell",
                "rewards")
# Every time the panel shows is in this time zone (UTC-3, Brasilia), whatever the PC's clock says.
# PANEL_UTC_OFFSET in .env changes it (hours, e.g. -3 or 1).
try:
    LOCAL_TZ = timezone(timedelta(hours=float(os.getenv("PANEL_UTC_OFFSET", "-3"))))
except ValueError:
    LOCAL_TZ = timezone(timedelta(hours=-3))
DEFAULT_STOP = "10%"
DEFAULT_MARKETS = "4"
DEFAULT_HEDGE = "60 min"
DEFAULT_BACK = "1 tick"     # v1.61 (was off: Dec 3-10 replay -$9 off vs about +$9 at 1 tick)


def back_ticks(txt):
    """The Back off box in ticks behind the best bid / ask: "off" -> 0, "1 tick" / "1" -> 1."""
    t = str(txt or "").strip().lower().replace("ticks", "").replace("tick", "").strip()
    if t in ("off", "no", "0", ""):
        return 0
    v = float(t.replace(",", "."))
    if v != int(v) or not 0 <= v <= 5:
        raise ValueError("0 to 5 ticks")
    return int(v)


HEDGE_CHOICES = ["off", "3 min", "15 min", "30 min", "60 min", "120 min", "360 min"]
HEDGE_MAX_MIN = 7 * 24 * 60      # v1.63: any typed number up to 7 days (was 1440)


def hedge_minutes(txt):
    """The Hedge after box in minutes: "off" -> 0, "3 min" / "3" / "2.5" -> minutes, "2h" / "2 hours" ->
    120 (ValueError otherwise). v1.63: any number of minutes up to 7 days."""
    t = str(txt or "").strip().lower().replace(",", ".")
    if t in ("off", "no", "0", ""):
        return 0.0
    mult = 1.0
    for unit, m in (("hours", 60.0), ("hour", 60.0), ("hrs", 60.0), ("hr", 60.0), ("h", 60.0),
                    ("minutes", 1.0), ("minute", 1.0), ("mins", 1.0), ("min", 1.0), ("m", 1.0)):
        if t.endswith(unit):
            t, mult = t[: -len(unit)].strip(), m
            break
    v = float(t) * mult
    if not 0 < v <= HEDGE_MAX_MIN:
        raise ValueError(f"1 to {HEDGE_MAX_MIN} minutes")
    return round(v, 4)


def stop_loss_usd(spec, bankroll):
    """Same rule as rewards_bot.config.stop_loss_usd: "10%" of the bankroll or a dollar amount."""
    txt = str(spec or "").strip().replace("$", "").replace(",", ".").replace(" ", "")
    if not txt:
        return round(0.10 * bankroll, 2)
    if txt.endswith("%"):
        return round(float(txt[:-1]) / 100 * bankroll, 2)
    return round(float(txt), 2)


POSITION_STOP_OFF = "off"


def position_stop_ok(spec):
    """Same rule as rewards_bot.config.position_stop_price: off, cents (5c) or a percent (30%)."""
    txt = str(spec or "").strip().lower().replace(",", ".").replace(" ", "")
    if txt in ("", "off", "none", "no", "0", "0c", "0%"):
        return True
    try:
        if txt.endswith("%"):
            return 0 < float(txt[:-1]) < 100
        v = float(txt[:-1]) if txt.endswith("c") else float(txt.lstrip("$"))
        v = v * 100 if not txt.endswith("c") and v < 1 else v
        return 0 < v < 100
    except ValueError:
        return False


def live_sizing(bankroll, markets=4, stop_loss=DEFAULT_STOP):
    """Same rule as rewards_bot.config.live_sizing (kept here so the panel needs no bot import)."""
    reserve = round(max(1.0, 0.04 * bankroll), 2)
    return {"bankroll": round(bankroll, 2), "reserve": reserve, "max_markets": markets,
            "max_market_usd": round(max(0.0, bankroll - reserve) / markets, 2),
            "max_loss": stop_loss_usd(stop_loss, bankroll)}
QUIET_EVENTS = ("quote",)
# Reward estimates are calibrated to what Polymarket really counted (reward_calibration): the
# bot's estimate is multiplied by earned / estimated over the last finished days. This is the
# factor before there is a finished day to measure.
REWARD_FACTOR = 1.0
CALIB_DAYS = 7


def est_market_days(events):
    """v1.57: the bot's reward estimate per UTC day and market, {day: {slug: $}}: each quote's
    est_reward_day over the time to the next quote of that market (gaps over 2 minutes not counted)."""
    est, last = {}, {}
    for q in sorted((e for e in events if e.get("event") == "quote"), key=lambda e: e.get("_epoch") or 0):
        mk, t, r = q.get("market"), q.get("_epoch") or 0, q.get("est_reward_day")
        if not mk or not isinstance(r, (int, float)):
            continue
        prev = last.get(mk)
        if prev and 0 < t - prev[0] <= 120:
            d = time.strftime("%Y-%m-%d", time.gmtime(prev[0]))
            day = est.setdefault(d, {})
            day[mk] = day.get(mk, 0.0) + prev[1] * (t - prev[0]) / 86400
        last[mk] = (t, r)
    return est


def rewards_by_market(events):
    """v1.57: Polymarket's own split of each UTC day's rewards over the markets, {day: {slug: $}},
    from the bot's "rewards_markets" events (the latest one per day counts)."""
    out = {}
    for e in sorted((e for e in events if e.get("event") == "rewards_markets"), key=lambda e: e.get("_epoch") or 0):
        day = {}
        for cid, m in (e.get("markets") or {}).items():
            name = (m or {}).get("slug") or cid[:10]
            try:
                day[name] = day.get(name, 0.0) + float((m or {}).get("earnings") or 0)
            except (TypeError, ValueError):
                continue
        out[e.get("date", "?")] = day
    return out


def reward_calibration(events, now=None):
    """What Polymarket really counted vs the bot's estimate, over the last CALIB_DAYS finished UTC
    days the bot quoted on: (factor, days used, estimated $, earned $), or None with no such day.
    The estimate is each quote's est_reward_day over the time to the next quote of that market
    (gaps over 2 minutes not counted); earned is the day's last "rewards" reading."""
    now = now or time.time()
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    est = {d: sum(v.values()) for d, v in est_market_days(events).items()}
    earned = lifetime_paid(events)
    days = sorted(d for d in est if d < today and est[d] >= 0.25 and d in earned)[-CALIB_DAYS:]
    if not days:
        return None
    e, g = sum(est[d] for d in days), sum(earned[d] for d in days)
    if e <= 0:
        return None
    return max(0.2, min(2.0, g / e)), len(days), e, g


# ---------------------------- small helpers ----------------------------------
def read_env():
    """KEY=value pairs from .env (just enough to know MAX_LOSS etc.)."""
    env = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def env_float(name, default):
    v = os.environ.get(name) or read_env().get(name)
    try:
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


# ---- Rules window: every rule the bot uses, with on/off and values (saved in <bot folder>\rules.json)
# (env name, group, label, kind, default value, on by default, value when off, help)
# kinds: flag (on/off only), terms (list of regexes), pct (typed 25 -> 0.25), cents (3 -> 0.03),
# usd / num / price (as typed). "off" None: the rule can't be switched off, only changed.
RULES = [
    ("BLOCK_EVENTS", "Picking markets", "Skip sports / esports matches and short events", "flag", None, True,
     None, "esports, matches, stages, tournaments, 'today' / 'this week' markets (G2 lost $4.60)"),
    ("EVENT_TERMS", "Picking markets", "  keywords for that rule", "terms", "EVENT_TERMS", True, None,
     "one regular expression per line, matched in the question and slug, any case"),
    ("BLOCK_AVOID", "Picking markets", "Skip weather, sports lines, short-term crypto, one-day markets", "flag",
     None, True, None, "prices that jump on news or ticks and pick off resting quotes"),
    ("AVOID_TERMS", "Picking markets", "  keywords for that rule", "terms", "AVOID_TERMS", True, None,
     "one regular expression per line"),
    ("MIN_DAY_ROI", "Picking markets", "Min 1d ROI (est. $/day ÷ order cost)", "pct", 25, True, 0,
     "%: under 25% fill losses ran 2-3x the rewards (research, Dec 3)"),
    ("MAX_VOLUME_24H", "Picking markets", "Max 24h volume", "usd", 5000, True, 0,
     "$/day: busy markets fill us ~10 times a day; losses 2.9x rewards over $5k"),
    ("MIN_AGE_H", "Picking markets", "Skip markets younger than", "num", 12, True, 0,
     "hours since the market was created (first 4 h lost 4x their rewards; 12 h came out best, research Dec 8)"),
    ("SCORE_BY_LOSS", "Picking markets", "Rank by rewards minus expected fill loss (skip when losses win)",
     "flag", None, True, None, "score = 0.8 x est. $/day - expected loss from the market's taker sells in the last "
     "72 h (live Dec 3-5: fills ate all the rewards; research Dec 8)"),
    ("FILL_RATIO", "Picking markets", "  share of a market's taker sells that fill us", "pct", 25, True, None,
     "% of taker sells of 5+ shares (live calibration)"),
    ("LOSS_PER_SHARE", "Picking markets", "  loss per share of our order on such a fill", "cents", 3, True, None,
     "cents (live fills lost 2.9c/share on average)"),
    ("MIN_VOLUME_24H", "Picking markets", "Min 24h volume", "usd", 100, False, 0,
     "$/day: skip markets that hardly trade"),
    ("MIN_BOOK_DEPTH", "Picking markets", "Thin-book floor", "usd", 250, True, 0,
     "$ of orders within 5c of the mid, both sides"),
    ("MIN_DAILY_RATE", "Picking markets", "Min reward pool", "usd", 10, True, 0, "$/day paid to the whole market"),
    ("SCAN_MAX_SPREAD", "Picking markets", "Max book spread", "cents", 3, True, None, "cents between bid and ask"),
    ("SCAN_MIN_DAYS_TO_END", "Picking markets", "Min days to the market's end", "num", 3, True, 0, "days"),
    ("SCAN_MAX_DAY_MOVE", "Picking markets", "Max price move in the last day", "cents", 10, True, 100, "cents"),
    ("MAX_SWING_1H", "Picking markets", "Swing pause: skip a market whose price ranged more than", "cents", 20,
     True, 0, "cents in the last hour (fills after a 20c+ swing lost 2.5x more; research Dec 4)"),
    ("PUMP_PCT", "Picking markets", "Pump pause: skip a market while a token is over its 1 h low by", "pct", 30,
     True, 0, "% (and 3c+). Dec 9: warhead YES 0.10 -> 0.195, we bought 0.18 and were dumped on"),
    ("SCAN_EVERY_MIN", "Picking markets", "Rescan every", "num", 1, True, None,
     "minutes (a scan takes ~5 s and runs in the background)"),
    ("PICK_HOLD_MIN", "Picking markets", "Keep a new pick at least", "num", 10, True, None,
     "minutes, unless it fails a filter (stops markets swapping on every rescan)"),
    ("LOOP_S", "Risk", "Main cycle (positions, hedge timer, stops) every", "num", 5, True, None, "seconds"),
    ("MAX_MARKET_SHARE", "Money", "Max share of the bankroll in one market", "pct", 40, True, 100,
     "%: the rest moves to the next best market"),
    ("MAX_BUY_PRICE", "Money", "Never buy a token above", "price", 0.90, True, None, "price (0-1)"),
    ("EXIT_DEPTH_MULT", "Risk", "Exit depth: bids within 2c must be at least", "num", 10, False, 0,
     "x our order (else the order is cut down, or the market skipped)"),
    ("MIN_BUY_PRICE", "Money", "Never buy a token below", "price", 0.20, False, 0,
     "price (0-1); off: cheap tokens give the most reward per $ at small bankrolls"),
    ("EXIT_EDGE", "Money", "Sell held shares at least this over their buy price", "cents", 1, True, None,
     "cents (the resting sell)"),
    ("JUMP_THRESHOLD", "Risk", "Jump guard: pull quotes when the mid moves", "cents", 3, True, 100, "cents ..."),
    ("JUMP_WINDOW_S", "Risk", "  ... within", "num", 60, True, None, "seconds ..."),
    ("JUMP_COOLDOWN_S", "Risk", "  ... then pause that market for", "num", 600, True, None, "seconds"),
    ("HOLD_DROP_PCT", "Risk", "Big-drop hold: don't hedge at market when the bid is under entry by", "pct", 20,
     True, 0, "%: hold, keep the resting sell (after 20%+ drops, holding lost 2-11c vs 8-20c selling)"),
    ("HOLD_MAX_H", "Risk", "  ... but sell at market once held for", "num", 6, True, None, "hours"),
    ("HEDGE_MAX_SLIP", "Risk", "A hedge sells at most this under the best bid", "cents", 2, True, None,
     "cents (the rest keeps its resting sell; Dec 9: a sweep averaged 3c under the bid)"),
    ("PASSIVE_EXIT_MIN", "Risk", "Before a hedge or a hold's end sells at market, offer the shares at the best ask for",
     "num", 30, True, 0, "minutes (v1.63: Dec 8-15, 17 timeout sells landed 16c under the mid in total)"),
    ("HEDGE_COOLDOWN_MIN", "Risk", "No new buys in a market after a hedge", "num", 30, True, 0, "minutes"),
    ("POS_STOP_PAUSE_MIN", "Risk", "No new buys in a market after a position stop", "num", 30, True, 0,
     "minutes"),
    ("MIN_HOURS_TO_END", "Risk", "Stop quoting before a market's end", "num", 48, True, 0, "hours"),
    ("ORDER_TTL_S", "Risk", "Orders expire by themselves after", "num", 300, True, None,
     "seconds (renewed while the bot runs)"),
    ("FAST_CHECK_S", "Risk", "Fast price check every", "num", 0.25, True, 0,
     "seconds, between cycles (0.25 at least: Polymarket allows 50 book reads a second; 0.25 s uses 4)"),
    ("FILL_RISK", "Risk", "Fill-risk rule: move a bid back or pull it after big sells", "flag", None, True, None,
     "per bid: when a sell in the last hour was bigger than the shares in front of us, go 1 tick further back "
     "or skip (replay Dec 3-10: -$9 actual, about +$12 with Back off 1 tick + this)"),
    ("FILL_RISK_MIN", "Risk", "  ... counting the sells of the last", "num", 60, True, None, "minutes"),
    ("STREAM", "Risk", "Live websocket feeds (prices and our fills)", "flag", None, True, None,
     "off: REST checks only"),
    ("TICK_LOG", "Risk", "Log every trade and best-price change of our markets", "flag", None, True, None,
     "state\\ticks\\, one file a day, kept for good: data to test pulling the bid before a sweep"),
]
RULE_SCALE = {"pct": 100.0, "cents": 100.0}


def rule_defaults():
    from rewards_bot import scanner
    out = {}
    for env, _g, _l, kind, default, on, _off, _h in RULES:
        if kind == "terms":
            default = "\n".join(getattr(scanner, default))
        out[env] = {"on": on, "value": default}
    return out


def rules_path(folder):
    return os.path.join(folder, "rules.json")


def load_rules(folder):
    """The Rules window's choices (defaults for anything not saved)."""
    out = rule_defaults()
    saved = read_json(rules_path(folder))
    from rewards_bot import scanner
    for env, rec in saved.items():
        if env in out and isinstance(rec, dict):
            out[env].update({k: rec[k] for k in ("on", "value") if k in rec})
    for env, added in getattr(scanner, "ADDED_TERMS", {}).items():
        # v1.64: a saved list that is the old built-in one (the Rules window saves every rule) gets the
        # new built-in terms too; a list edited by hand is left as it is
        if env in out and isinstance(saved.get(env), dict):
            lines = [x.strip() for x in str(out[env].get("value") or "").splitlines() if x.strip()]
            old = [t for t in getattr(scanner, env) if t not in added]
            if lines == old:
                out[env]["value"] = "\n".join(getattr(scanner, env))
    return out


def rules_env(rules):
    """The rules as the bot's environment (what its config reads)."""
    defaults = rule_defaults()
    env = {}
    for name, _g, _l, kind, _d, _on, off, _h in RULES:
        r = rules.get(name, defaults[name])
        on = bool(r.get("on", True))
        if kind == "flag":
            env[name] = "true" if on else "false"
        elif kind == "terms":
            lines = [x.strip() for x in str(r.get("value") or "").splitlines() if x.strip()]
            same = lines == [x.strip() for x in str(defaults[name]["value"]).splitlines() if x.strip()]
            env[name] = "" if same else ";;".join(lines)       # "" = the bot's built-in list
            if name == "EVENT_TERMS" and not rules.get("BLOCK_EVENTS", {}).get("on", True):
                env[name] = ""
        else:
            v = float(r.get("value")) if on or off is None else float(off)
            env[name] = f"{v / RULE_SCALE.get(kind, 1.0):g}"
    return env


def send_live_rules(state_dir, rules):
    """v1.62: hand saved rules to the running bot (state\\live_rules.json; the bot applies them on its
    next look, within a second or so). Error text, or None."""
    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp = os.path.join(state_dir, "live_rules.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "env": rules_env(rules)}, f)
        os.replace(tmp, os.path.join(state_dir, "live_rules.json"))
    except OSError as e:
        return str(e)
    return None


def check_rules(rules):
    """Error text for a value that is not a number, or None."""
    for name, _g, label, kind, _d, _on, _off, _h in RULES:
        if kind in ("flag", "terms"):
            continue
        try:
            v = float(str(rules[name]["value"]).replace(",", ".").replace("$", "").replace("%", ""))
        except (KeyError, ValueError):
            return f"{label.strip(' .')}: type a number."
        if v < 0:
            return f"{label.strip(' .')}: can't be negative."
        rules[name]["value"] = v
    return None


class BotProfile:
    """One bot the panel runs: its own folder for state/, logs and archives, and its settings.

    The main bot uses state/ next to the exe and the settings in .env, exactly as before. Extra
    bots (the $500 one) keep everything in a subfolder and get their settings on top of .env;
    any of them can be changed in .env with a BOT<key>_ prefix, e.g. BOT500_MAX_MARKETS=15."""

    def __init__(self, key, title, folder, settings=None, modes=None, sizable=False):
        self.key, self.title, self.dir = key, title, folder
        self.sizable = sizable            # the panel shows a Bankroll box for this bot
        self.chosen = {}                  # settings picked in that box (win over everything)
        self.main = key == "100"
        self.defaults = settings or {}
        self.modes = modes or list(MODES)
        self.state_dir = os.path.join(folder, "state")
        self.events = os.path.join(self.state_dir, "events.jsonl")
        self.equity = os.path.join(self.state_dir, "equity.csv")
        self.state_file = os.path.join(self.state_dir, "state.json")
        self.status_file = os.path.join(self.state_dir, "bot_status.json")
        self.pause_file = os.path.join(self.state_dir, "bot.pause")
        self.stop_file = os.path.join(self.state_dir, "bot.stop")
        self.kill_file = os.path.join(self.state_dir, "bot.kill")
        self.scanner = os.path.join(self.state_dir, "scanner.json")
        self.log = os.path.join(folder, "state_console.log")
        self.archive = os.path.join(folder, "state_archive")

    def settings(self):
        """Environment the bot gets on top of .env (empty for the main bot)."""
        if self.main:
            return {}
        out = dict(self.defaults)
        prefix = f"BOT{self.key}_"
        for src in (read_env(), os.environ):
            for k, v in src.items():
                if k.startswith(prefix) and v not in (None, ""):
                    out[k[len(prefix):]] = v
        if self.sizable:                     # the Rules window (live bot)
            out.update(rules_env(load_rules(self.dir)))
        out.update(self.chosen)
        out["STATE_DIR"] = self.state_dir
        return out

    def setting(self, name, default):
        v = self.settings().get(name)
        if v is None:
            return env_float(name, default)
        try:
            return float(v)
        except ValueError:
            return default

    def summary(self):
        f = self.setting
        if str(self.settings().get("BANKROLL", "")).lower() == "all":
            stop = str(self.settings().get("STOP_LOSS") or DEFAULT_STOP).strip()
            stop = stop if stop.endswith("%") else f"${stop.lstrip('$')}"
            return (f"whole account balance, split over {f('MAX_MARKETS', 4):g} markets by $/day per $, ~4% kept "
                    f"back, stop-loss at -{stop} (sized when it starts){self.pstop_summary()}")
        return (f"${f('BANKROLL', 100):g} bankroll, ${f('RESERVE', 15):g} kept in reserve, up to "
                f"{f('MAX_MARKETS', 4):g} markets (money split by $/day per $), "
                f"stop-loss at -${f('MAX_LOSS', 10):g}{self.pstop_summary()}")

    def pstop_summary(self):
        ps = str(self.settings().get("POSITION_STOP") or "").strip()
        return f", each position sold at market {ps} under its buy price" if ps else ""

    def bot_args(self):
        """Extra command-line words that tell this bot's process apart from the others."""
        return [] if self.main else ["--bot", self.key]

    def owns(self, args):
        """Does a running bot's command line belong to this profile in this folder?"""
        return bot_key(args) == self.key and in_this_folder(args)


MAIN_KEY = "100"
OLD_MODES = ["Dry run (log only)"]
# The live bot's starting settings. The Bankroll / Stop-loss boxes set the money-related ones.
SHARED = {"BANKROLL": "25", "RESERVE": "1", "MAX_MARKETS": "4", "MAX_MARKET_USD": "6",
          "MAX_LOSS": "2.5",
          # look for price jumps every 0.5 s instead of 2 s (one batched book read per look)
          "FAST_CHECK_S": "0.25"}
PROFILES = [
    # Live first: it is the one that matters. The only tab with live trading, and it only
    # trades live: two live bots on one wallet would cancel each other's orders.
    BotProfile("live", "Live", os.path.join(BASE_DIR, "live"), settings=dict(SHARED),
               modes=["Live (REAL MONEY)"], sizable=True),
]
# Paper bots that are gone (the $100 / $500 tabs before v1.17, the Paper tab before v1.30). No
# longer shown or counted in Results, but a bot still running from one of them is found and can be
# stopped (see App.check_old_bots), and their files stay where they are.
OLD_PROFILES = [
    BotProfile(MAIN_KEY, "$100 bot", BASE_DIR, modes=OLD_MODES),
    BotProfile("paper", "Paper", os.path.join(BASE_DIR, "paper"), modes=OLD_MODES),
    BotProfile("500", "$500 bot", os.path.join(BASE_DIR, "paper-500"),
               settings={"BANKROLL": "500", "RESERVE": "50", "MAX_MARKETS": "20",
                         "MAX_MARKET_USD": "50", "MAX_LOSS": "50"},
               modes=OLD_MODES),
]


def profile_by_key(key):
    return next((p for p in PROFILES + OLD_PROFILES if p.key == key), OLD_PROFILES[0])


def bot_key(args):
    """Which bot a command line runs: the word after --bot, or the main bot."""
    words = args.split()
    if "--bot" in words:
        i = words.index("--bot")
        return words[i + 1] if i + 1 < len(words) else ""
    return MAIN_KEY


def first_word(args):
    a = args.strip()
    if a.startswith('"') and '"' in a[1:]:
        return a[1:a.index('"', 1)]
    return a.split()[0] if a.split() else ""


def in_this_folder(args):
    """True if a bot process was started from this folder: the exe next to this panel, or the
    .venv here. Bots from other folders (an older copy of the exe, the POLY COPY test) are not
    ours to show or stop. A bare `python -m rewards_bot.bot run` counts for
    the source version, which has no way to tell."""
    exe = first_word(args)
    if not os.path.isabs(exe):
        return not FROZEN and "--run-bot" not in args
    norm = os.path.normcase(os.path.abspath(exe))
    base = os.path.normcase(BASE_DIR)
    return os.path.dirname(norm) == base or norm.startswith(os.path.join(base, ".venv") + os.sep)


def own_process_env(base=None):
    """Environment for starting this exe again as a separate program (the bot, or the panel after
    an update). Without PYINSTALLER_RESET_ENVIRONMENT the new process reuses this process's
    unpacked files in %TEMP%\\_MEI..., which are deleted when this process exits: the panel
    reopened after an update then fails with "DLL load failed while importing _tkinter", and a
    bot outlives the panel with half its files gone."""
    env = dict(os.environ if base is None else base)
    if FROZEN:
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def bot_python():
    """The venv's python.exe if there is one, else the python running this panel."""
    for p in (os.path.join(BASE_DIR, ".venv", "Scripts", "python.exe"),
              os.path.join(BASE_DIR, ".venv", "bin", "python")):
        if os.path.exists(p):
            return p
    exe = sys.executable
    if WINDOWS and os.path.basename(exe).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.exists(cand):
            return cand
    return exe


CORE_PACKAGES = ("requests>=2.31", "python-dotenv>=1.0", "websocket-client>=1.6")


def venv_base_python():
    """Python used to create .venv: prefer 3.13/3.12/3.11 via the Windows py launcher, since the
    live trading client's dependencies have no prebuilt packages for brand-new versions yet."""
    if WINDOWS and shutil.which("py"):
        for v in ("3.13", "3.12", "3.11"):
            try:
                r = subprocess.run(["py", f"-{v}", "-c", "pass"], capture_output=True, timeout=30,
                                   creationflags=NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                break
            if r.returncode == 0:
                return ["py", f"-{v}"]
    base = sys.executable
    if WINDOWS and os.path.basename(base).lower() == "pythonw.exe":
        cand = os.path.join(os.path.dirname(base), "python.exe")
        base = cand if os.path.exists(cand) else base
    return [base]


def pid_alive(pid):
    if not pid:
        return False
    if WINDOWS:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return k32.GetLastError() == 5             # access denied -> it exists
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                    # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_bot_cmdline(args):
    return ("rewards_bot" in args and " run" in args and "control_panel" not in args) \
        or "--run-bot" in args


def find_bot_processes():
    """[(pid, command line)] of every running bot: `python -m rewards_bot.bot run` or
    `PolyRewardsBot.exe --run-bot`. A one-file exe runs as a launcher plus a child with the
    same command line; only the outermost process of each pair is listed."""
    try:
        if WINDOWS:
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                   "Get-CimInstance Win32_Process -Filter \"Name like 'python%' or Name like "
                   "'PolyRewardsBot%'\" | ForEach-Object { "
                   "\"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.CommandLine)\" }"]
        else:
            cmd = ["ps", "-eo", "pid=,ppid=,args="]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                             creationflags=NO_WINDOW).stdout
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split("\t", 2) if WINDOWS else line.split(None, 2)
        if len(parts) < 3 or not parts[0].strip().isdigit() or not parts[1].strip().isdigit():
            continue
        pid, ppid, args = int(parts[0]), int(parts[1]), parts[2].strip()
        if is_bot_cmdline(args) and pid != os.getpid():
            rows.append((pid, ppid, args))
    pids = {r[0] for r in rows}
    return [(pid, args) for pid, ppid, args in rows if ppid not in pids]


def force_kill(pid):
    """Kill pid, but only after checking it really is a rewards bot process."""
    if pid not in {p for p, _ in find_bot_processes()}:
        return False
    if WINDOWS:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=NO_WINDOW)
    else:
        import signal
        os.kill(pid, signal.SIGTERM)
    return True


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(datetime.now().isoformat())


def remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def open_path(path):
    if WINDOWS:
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def human_duration(secs):
    secs = max(0, int(secs))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}d {h}h {m}m"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


_DUR = re.compile(r"(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?")
_DATE_FMTS = ("%a %d %b %Y", "%d %b %Y %H:%M", "%d %b %Y %H:%M:%S", "%d %b %H:%M:%S", "%d %b %H:%M", "%Y-%m-%d", "%d %b %Y")


def sort_key(text):
    """How a table cell sorts: numbers, money, %, durations and dates by value, then text; blanks
    and "-" last. (0, number) / (1, text) / (2, 0)."""
    t = str(text).strip()
    if t in ("", "-", "?", "…", "none"):
        return (2, 0.0)
    c = t.replace("$", "").replace(",", "").replace("%", "").replace("+", "").replace("×", "")
    for pre in ("now ", "sell "):
        if c.startswith(pre):
            c = c[len(pre):]
    try:
        return (0, float(c))
    except ValueError:
        pass
    m = _DUR.fullmatch(t)
    if m and any(m.groups()):
        d, h, mi, se = (int(x or 0) for x in m.groups())
        return (0, float(d * 86400 + h * 3600 + mi * 60 + se))
    for fmt in _DATE_FMTS:
        try:
            d = datetime.strptime(t, fmt)
        except ValueError:
            continue
        return (0, (d if "%Y" in fmt else d.replace(year=2000)).timestamp())
    m = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*\(", c)
    if m:
        return (0, float(m.group(1)))
    return (1, t.lower())


_SORTS = {}            # str(tree) -> [(column, descending)]


def apply_sort(tree):
    """Put a table's rows in its chosen order (click a heading; Alt- or Shift-click adds another
    key). Rows tagged "total" stay at the bottom. Called after every refresh of the table."""
    spec = _SORTS.get(str(tree))
    if not spec:
        return
    items = list(tree.get_children(""))
    cols = list(tree["columns"])
    pinned = [i for i in items if "total" in (tree.item(i, "tags") or ())]
    rows = [i for i in items if i not in pinned]
    vals = {i: tree.item(i, "values") for i in rows}

    def cell(i, c):
        v = vals[i]
        k = cols.index(c)
        return v[k] if k < len(v) else ""
    for c, desc in reversed(spec):
        if c not in cols:
            continue
        keyed = [(sort_key(cell(i, c)), i) for i in rows]
        have = [x for x in keyed if x[0][0] < 2]
        blank = [i for k, i in keyed if k[0] == 2]
        have.sort(key=lambda x: x[0], reverse=desc)
        rows = [i for _, i in have] + blank
    new = rows + pinned
    if new != items:
        for n, i in enumerate(new):
            tree.move(i, "", n)


def enable_columns(tree, name, path):
    """Drag a heading onto another to move that column; click a heading to sort by it (again:
    reverse, a third time: off); Alt- or Shift-click adds it as the next sort key. Order and
    sort are remembered in `path` ("<name>:order", "<name>:sort")."""
    all_cols = list(tree["columns"])
    titles = {c: tree.heading(c, "text") for c in all_cols}
    data = read_json(path)
    order = data.get(name + ":order")
    if isinstance(order, list) and sorted(order) == sorted(all_cols):
        tree["displaycolumns"] = order
    saved = data.get(name + ":sort")
    _SORTS[str(tree)] = [(c, bool(d)) for c, d in saved if c in all_cols] \
        if isinstance(saved, list) and all(isinstance(x, list) and len(x) == 2 for x in saved) else []
    drag = {}

    def save(key, value):
        d = read_json(path)
        d[key] = value
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f)
        except OSError:
            pass

    def titles_now():
        spec = _SORTS.get(str(tree)) or []
        for c in all_cols:
            mark = ""
            for n, (sc, desc) in enumerate(spec):
                if sc == c:
                    mark = (" ▼" if desc else " ▲") + (str(n + 1) if len(spec) > 1 else "")
            tree.heading(c, text=titles[c] + mark)

    def shown():
        d = list(tree["displaycolumns"])
        return all_cols if d in (["#all"], []) else d

    def col_at(x):
        c = tree.identify_column(x)            # "#n" counts the shown columns
        try:
            return shown()[int(c[1:]) - 1]
        except (ValueError, IndexError):
            return None

    def press_heading(e):
        drag.clear()
        if tree.identify_region(e.x, e.y) == "heading":
            drag["col"], drag["x"] = col_at(e.x), e.x

    def drop_heading(e):
        src, x0 = drag.pop("col", None), drag.pop("x", e.x)
        if not src or tree.identify_region(e.x, e.y) != "heading":
            return
        dst = col_at(e.x)
        if dst == src and abs(e.x - x0) < 6:       # a click: sort
            add = bool(e.state & (0x20000 if WINDOWS else 0x8)) or bool(e.state & 0x1)
            spec = list(_SORTS.get(str(tree)) or [])
            have = [n for n, (c, _d) in enumerate(spec) if c == src]
            if add:
                if have:
                    spec[have[0]] = (src, not spec[have[0]][1])
                else:
                    spec.append((src, False))
            elif have and len(spec) == 1:
                spec = [] if spec[0][1] else [(src, True)]       # ascending -> descending -> off
            elif have and have[0] == 0:
                spec = [(src, not spec[0][1])]
            else:
                spec = [(src, False)]
            _SORTS[str(tree)] = spec
            save(name + ":sort", [list(x) for x in spec])
            titles_now()
            apply_sort(tree)
            return
        if not dst or dst == src:
            return
        cols = shown()
        i_src, i_dst = cols.index(src), cols.index(dst)
        cols.pop(i_src)
        cols.insert(i_dst, src)                # right of dst when moving right, else left of it
        tree["displaycolumns"] = cols
        save(name + ":order", cols)

    tree.bind("<ButtonPress-1>", press_heading, add="+")
    tree.bind("<ButtonRelease-1>", drop_heading, add="+")
    titles_now()


def tail_lines(path, n=1, nbytes=8192):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - nbytes))
            lines = f.read().decode("utf-8", "replace").strip().splitlines()
            return lines[-n:]
    except OSError:
        return []


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def to_epoch(ts):
    """Event timestamps are ISO strings ("2026-12-02T07:55:48Z") or unix seconds (fills)."""
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def fmt_time(epoch, fmt="%d %b %H:%M:%S"):
    if not epoch:
        return "?"
    try:
        return datetime.fromtimestamp(epoch, LOCAL_TZ).strftime(fmt)
    except (OverflowError, OSError, ValueError):
        return "?"


def local_day(epoch):
    """The panel's day (UTC-3) of a time, as 2026-12-04."""
    return fmt_time(epoch, "%Y-%m-%d")


def now_local():
    return datetime.now(LOCAL_TZ)


_ISO_Z = re.compile(r"\b(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d)?)(?:\.\d+)?Z")
_HM_Z = re.compile(r"\b(\d\d):(\d\d)Z\b")


def localize_text(text):
    """Times the bot writes in UTC ("2026-12-04T03:47:55Z", "14:05Z") shown in the panel's zone."""
    if not isinstance(text, str) or "Z" not in text:
        return text

    def iso(m):
        sec = len(m.group(2)) > 5
        return fmt_time(to_epoch(f"{m.group(1)}T{m.group(2)}Z"), "%d %b %H:%M:%S" if sec else "%d %b %H:%M")

    def hm(m):
        now = datetime.now(timezone.utc)
        t = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if (t - now).total_seconds() > 12 * 3600:        # "23:50Z" written just before midnight
            t -= timedelta(days=1)
        elif (now - t).total_seconds() > 12 * 3600:
            t += timedelta(days=1)
        return fmt_time(t.timestamp(), "%H:%M")
    return _HM_Z.sub(hm, _ISO_Z.sub(iso, text))


def money(v, sign=False):
    if not isinstance(v, (int, float)):
        return "-"
    s = f"${abs(v):,.2f}"
    if v < 0:
        return "-" + s
    return ("+" + s) if sign and v > 0 else s


def pretty_market(slug):
    s = str(slug or "?").replace("-", " ")
    return s[:1].upper() + s[1:]


# ---------------------------- events file ------------------------------------
class EventFeed:
    """Reads state/events.jsonl incrementally and keeps what the panel needs."""

    def __init__(self, path):
        self.path = path
        self.reset()

    def reset(self):
        self.offset = 0
        self.partial = b""
        self.markets = {}          # slug -> {"quote": rec, "status": (kind, why, epoch), "seen": epoch}
        self.paid = {}             # live: date -> reward $ Polymarket reports for that day
        self.fills = []
        self.buys = {}             # slug -> {"YES"/"NO": price of the last buy fill in the log}
        self.last_start = None
        self.last_epoch = 0.0
        self.stop_loss = None

    def read_new(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            if self.offset:
                self.reset()
            return []
        if size < self.offset:            # file was replaced/truncated: start over
            self.reset()
        if size == self.offset:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = self.partial + f.read()
            self.offset = f.tell()
        lines = data.split(b"\n")
        self.partial = lines.pop()        # last piece may be half-written
        recs = []
        for raw in lines:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rec["_epoch"] = to_epoch(rec.get("ts"))
            self.absorb(rec)
            recs.append(rec)
        return recs

    def absorb(self, rec):
        ev, ep = rec.get("event"), rec["_epoch"]
        self.last_epoch = max(self.last_epoch, ep)
        slug = rec.get("market")
        m = self.markets.setdefault(slug, {"quote": None, "status": None, "seen": 0.0}) if slug \
            and ev in ("quote", "skip", "pulled", "fill", "dropped",
                       "exit_only") \
            else None
        if m is not None:
            m["seen"] = max(m["seen"], ep)
        if ev == "quote":
            m["quote"] = rec
            m["status"] = ("quoting", "", ep)
        elif ev == "skip":
            m["status"] = ("skipped", rec.get("why", ""), ep)
        elif ev == "pulled":
            m["status"] = ("pulled", rec.get("why", ""), ep)
        elif ev == "dropped":
            m["status"] = ("dropped", "", ep)
        elif ev == "exit_only":
            m["exiting"] = True
        elif ev == "fill":
            self.fills.append(rec)
            px = rec.get("price")
            if rec.get("side") == "BUY" and isinstance(px, (int, float)) and 0 < px < 1 and slug:
                self.buys.setdefault(slug, {})[rec.get("token", "")] = px
        elif ev == "rewards":
            self.paid[rec.get("date", "?")] = paid_total(rec.get("data"))
        elif ev == "start":
            self.last_start = rec
            self.stop_loss = None
        elif ev == "STOP_LOSS":
            self.stop_loss = rec


def pool_text(v):
    return f"${v:,.0f}" if isinstance(v, (int, float)) else "-"


def day_roi_text(est_day, cost):
    """1-day ROI of a market's orders: estimated rewards a day / what the orders cost."""
    if not isinstance(est_day, (int, float)) or not isinstance(cost, (int, float)) or cost <= 0:
        return "-"
    return f"{est_day / cost:.0%}"


def open_pnl(q, buys=None):
    """(value at mid, P&L against the buy price, positions held, positions with no known buy price)
    of one market's quote event. The buy price is the bot's average from Polymarket (yes_entry /
    no_entry), or else the last buy fill seen in the log (`buys`: {"YES": price, "NO": price})."""
    mid = q.get("mid")
    if not isinstance(mid, (int, float)):
        return 0.0, 0.0, 0, 0
    buys = buys or {}
    value = pnl = 0.0
    n = unknown = 0
    for tok, pos_k, ent_k, px in (("YES", "pos_yes", "yes_entry", mid), ("NO", "pos_no", "no_entry", 1 - mid)):
        sh = q.get(pos_k) or 0
        if sh > 0.01:
            n += 1
            value += sh * px
            entry = q.get(ent_k) if isinstance(q.get(ent_k), (int, float)) else buys.get(tok)
            if isinstance(entry, (int, float)) and entry > 0:
                pnl += sh * (px - entry)
            else:
                unknown += 1
    return value, pnl, n, unknown


def open_pnl_text(q, buys=None):
    """The Markets tab's Open P&L cell."""
    if not q:
        return "-"
    _, pnl, n, unknown = open_pnl(q, buys)
    if not n:
        return "-"
    return "?" if unknown == n else money(pnl, True)


def slug_of_iid(iid):
    """The market slug kept in a table row's id ("m:<slug>" or "<n>|<slug>")."""
    iid = str(iid or "")
    if iid == "m:__total__":
        return ""                                  # the Markets tab's totals row
    if iid.startswith("m:"):
        return iid[2:]
    return iid.split("|", 1)[1] if "|" in iid else ""


def selling_only(q):
    """True when a market's last quote only sells shares we hold (no buy orders): a market the
    scanner dropped while we hold shares, or a pick that is waiting to sell a fill."""
    quotes = (q or {}).get("quotes") or []
    held = ((q or {}).get("pos_yes") or 0) > 0.01 or ((q or {}).get("pos_no") or 0) > 0.01
    return held and not any(str(x).startswith("BUY") for x in quotes)


def market_url(slug):
    """The market's page on Polymarket."""
    return f"https://polymarket.com/market/{slug}" if slug else ""


def age_text(hours):
    """A market's age: "9h" under two days, else "12d"."""
    if not isinstance(hours, (int, float)) or hours < 0:
        return "-"
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.0f}d"


def markets_totals(rows):
    """Markets tab totals from [(order cost, est. $/day)] of the markets quoting: the money in
    orders, the est. $/day, and the 1d ROI of the whole (est. $/day / order cost, so bigger
    orders weigh more)."""
    cost = sum(c for c, _ in rows if isinstance(c, (int, float)))
    est = sum(e for _, e in rows if isinstance(e, (int, float)))
    return cost, est, (est / cost if cost > 0 else None)


def orders_cost(quotes):
    """$ shares x price of orders written like "BUY YES 20@0.24" (buys: cash they tie up;
    sells: what they pay if filled)."""
    total = 0.0
    for q in quotes or []:
        try:
            size, price = q.split()[-1].split("@")
            total += float(size) * float(price)
        except (ValueError, IndexError):
            pass
    return total


def paid_total(data):
    """Sum of "earnings" in Polymarket's rewards answer for one day (a list of entries)."""
    rows = data if isinstance(data, list) else (data or {}).get("data", []) if isinstance(data, dict) else []
    total = 0.0
    for r in rows:
        try:
            total += float(r.get("earnings") or 0)
        except (AttributeError, TypeError, ValueError):
            pass
    return total


SESSION_KEYS = ('"event": "start"', '"event": "fill"', '"event": "rewards"', '"event": "bankroll_set"',
                '"event": "quote"', '"event": "hedge"', '"event": "kill_switch"',
                '"event": "deposit"', '"event": "withdrawal"')


def quote_value(q):
    """$ a market ties up at one quote: its buy orders plus the shares held at the mid."""
    total = 0.0
    for s in q.get("on_book") if isinstance(q.get("on_book"), list) else (q.get("quotes") or []):
        try:
            side, _tok, rest = str(s).split(" ", 2)
            size, price = rest.split("@")
            if side == "BUY":
                total += float(size) * float(price)
        except ValueError:
            continue
    mid = q.get("mid")
    if isinstance(mid, (int, float)):
        total += float(q.get("pos_yes") or 0) * mid + float(q.get("pos_no") or 0) * (1 - mid)
    return total


_SUMMARY_CACHE = {}        # v1.59: state folder -> what was read so far (files are only appended to)
_SUMMARY_DISK = "summary_cache.pkl"     # in state_archive\: archived sessions never change


def _new_acc():
    return {"eq_off": 0, "ev_off": 0, "eq_size": -1, "ev_size": -1, "rows": [], "mode": "", "fills": 0,
            "buys": 0, "paid": {}, "first_set": None, "hedges": 0, "kills": 0, "transfers": [],
            "fill_days": {}, "quoted": set(), "minutes": {}}


def _read_new(path, off):
    """Complete lines appended to a file since `off`: (lines, new offset)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return [], off
    if size < off:
        return None, 0                      # the file was replaced: read it again from the start
    if size == off:
        return [], off
    with open(path, "rb") as f:
        f.seek(off)
        chunk = f.read(size - off)
    end = chunk.rfind(b"\n") + 1
    return chunk[:end].decode("utf-8", errors="replace").splitlines(), off + end


def _summary_disk_load(folder):
    import pickle
    try:
        with open(os.path.join(folder, _SUMMARY_DISK), "rb") as f:
            return pickle.load(f)
    except Exception:
        return {}


def _summary_disk_save(folder, data):
    import pickle
    try:
        tmp = os.path.join(folder, _SUMMARY_DISK + ".tmp")
        with open(tmp, "wb") as f:
            pickle.dump(data, f)
        os.replace(tmp, os.path.join(folder, _SUMMARY_DISK))
    except Exception:
        pass


_SUMMARY_LOCK = threading.Lock()        # the history thread and the Results tab both read sessions


def _summary_acc(state_dir):
    with _SUMMARY_LOCK:
        return _summary_acc_locked(state_dir)


def _summary_acc_locked(state_dir):
    """v1.59: equity.csv and events.jsonl are read once; later calls read only what was added
    (the Results tab used to re-read the whole 20+ MB events file every time). Archived sessions
    are also kept on disk, so even the first opening after a restart is quick."""
    key = os.path.normcase(os.path.abspath(state_dir))
    parent = os.path.dirname(key)
    archived = os.path.basename(parent).lower() == "state_archive"
    eq_path, ev_path = os.path.join(state_dir, "equity.csv"), os.path.join(state_dir, "events.jsonl")
    acc = _SUMMARY_CACHE.get(key)
    if acc is None and archived:
        acc = _summary_disk_load(parent).get(os.path.basename(key))
    if acc is None:
        acc = _new_acc()
    sizes = []
    for pth in (eq_path, ev_path):
        try:
            sizes.append(os.path.getsize(pth))
        except OSError:
            sizes.append(-1)
    if sizes == [acc["eq_size"], acc["ev_size"]]:
        _SUMMARY_CACHE[key] = acc
        return acc
    lines, off = _read_new(eq_path, acc["eq_off"])
    if lines is None:
        acc = _new_acc()
        lines, off = _read_new(eq_path, 0)
    for line in lines:
        parts = line.strip().split(",")
        if len(parts) < 4 or parts[0] == "ts":
            continue
        ep = to_epoch(parts[0])
        try:
            acc["rows"].append((ep, float(parts[1]), float(parts[2]), float(parts[3])))
        except ValueError:
            continue
    acc["eq_off"] = off
    lines, off = _read_new(ev_path, acc["ev_off"])
    if lines is None:                       # events replaced: start over (equity too)
        _SUMMARY_CACHE.pop(key, None)
        acc2 = _new_acc()
        acc2["rows"], acc2["eq_off"] = acc["rows"], acc["eq_off"]
        acc = acc2
        lines, off = _read_new(ev_path, 0)
    for line in lines:
        if not any(k in line for k in SESSION_KEYS):
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        ev = r.get("event")
        if ev == "start" and not acc["mode"]:
            acc["mode"] = r.get("mode", "")
        elif ev == "fill":
            acc["fills"] += 1
            acc["buys"] += r.get("side") == "BUY"
            fd = acc["fill_days"].setdefault(local_day(to_epoch(r.get("ts"))), [0, 0])
            fd[0] += 1
            fd[1] += r.get("side") == "BUY"
        elif ev == "rewards":
            acc["paid"][r.get("date", "?")] = paid_total(r.get("data"))
        elif ev == "bankroll_set" and acc["first_set"] is None:
            acc["first_set"] = r
        elif ev == "hedge":
            acc["hedges"] += 1
        elif ev == "kill_switch":
            acc["kills"] += 1
        elif ev in ("deposit", "withdrawal"):
            try:
                acc["transfers"].append((to_epoch(r.get("ts")) or 0, float(r.get("usdc") or 0),
                                         to_epoch(r.get("since")), to_epoch(r.get("until"))))
            except (TypeError, ValueError):
                pass
        elif ev == "quote":
            mk = r.get("market", "")
            if any(str(x).startswith("BUY") for x in r.get("quotes") or []):
                acc["quoted"].add(mk)
            minute = (to_epoch(r.get("ts")) or 0) // 60
            acc["minutes"].setdefault(minute, {})[mk] = quote_value(r)
    acc["ev_off"] = off
    acc["eq_size"], acc["ev_size"] = sizes
    _SUMMARY_CACHE[key] = acc
    if archived:
        disk = _summary_disk_load(parent)
        disk[os.path.basename(key)] = acc
        _summary_disk_save(parent, disk)
    return acc


def session_summary(state_dir):
    """One session (a state folder, current or archived): run time, P&L, rewards, fills.
    None if the bot never ran there."""
    acc = _summary_acc(state_dir)
    # copies of what callers may change, so the cache stays as read (rows and minutes are only read)
    rows, mode, fills, buys, paid, first_set = (acc["rows"], acc["mode"], acc["fills"], acc["buys"],
                                                dict(acc["paid"]), acc["first_set"])
    hedges, kills, transfers = acc["hedges"], acc["kills"], list(acc["transfers"])
    fill_days = {d: list(v) for d, v in acc["fill_days"].items()}
    quoted, minutes = set(acc["quoted"]), acc["minutes"]
    if not rows:
        return None
    secs, last = 0.0, None
    run_days = {}                                  # v1.57: seconds run per panel day
    for ep, *_ in rows:
        if last is not None and 0 <= ep - last <= RunClock.GAP_S:
            secs += ep - last
            d = local_day(ep)
            run_days[d] = run_days.get(d, 0.0) + ep - last
        last = ep
    start_eq = rows[0][2] - rows[0][3]
    pnl = rows[-1][3]
    # Before v1.20 a live bot could take its baseline from the cash alone, without the shares
    # already held, and later show their value as profit. The first start's own reading of
    # cash + positions (bankroll_set) is the real starting equity, so use it when it is higher.
    try:
        true_start = float(first_set.get("cash") or 0) + float(first_set.get("positions") or 0)
    except (AttributeError, TypeError, ValueError):
        true_start = 0.0
    if first_set and float(first_set.get("positions") or 0) > 0 and true_start > start_eq + 0.5:
        start_eq = true_start
        pnl = rows[-1][2] - start_eq
    rewards = sum(paid.values()) if paid else 0.0
    total = pnl + rewards
    peak, dd = None, 0.0
    for _ep, _cash, eq, _p in rows:
        peak = eq if peak is None else max(peak, eq)
        dd = max(dd, peak - eq)
    deployed = (sum(sum(v.values()) for v in minutes.values()) / len(minutes)) if minutes else 0.0
    return {"start": rows[0][0], "end": rows[-1][0], "secs": secs, "mode": mode or "?",
            "max_dd": dd, "deployed": deployed, "hedges": hedges, "kills": kills,
            "markets": len(quoted), "quoted": quoted,
            "start_equity": start_eq, "end_equity": rows[-1][2], "pnl": pnl, "rewards": rewards,
            "start_cash": rows[0][1], "end_cash": rows[-1][1],
            "transfers": transfers, "deposits": sum(x[1] for x in transfers),
            "cash_pts": [(ep, c) for ep, c, *_ in rows],
            "eq_days": equity_days(rows), "fill_days": fill_days, "run_days": run_days,
            "rewards_kind": "earned" if paid else "-",
            "total": total, "fills": fills, "buys": buys, "paid_days": paid,
            "roi": total / start_eq if start_eq > 0 else None,
            "per_h": total / (secs / 3600) if secs >= 180 else None}


def transfer_rows(sess):
    """The money put in and taken out, oldest first, for the Results list: the first session's
    start, each deposit/withdrawal the bot found, and any change of balance between one session's
    end and the next one's start (money moved while the bot was reset, or prices moving while it
    was stopped). Returns (rows, net put in)."""
    rows, net = [], 0.0
    for i, sm in enumerate(sess):
        if i == 0:
            net = sm["start_equity"]
            rows.append({"t": sm["start"], "type": "start", "usdc": net, "net": net,
                         "what": "equity at the first session's start"})
        else:
            gap = sm["start_equity"] - (sess[i - 1].get("end_equity") or 0.0)
            if abs(gap) >= 1.0:
                net += gap
                rows.append({"t": sm["start"], "type": "between", "usdc": gap, "net": net,
                             "what": "balance changed between sessions (a deposit/withdrawal, or "
                                     "shares moving in price while stopped)"})
        for t, u, *when in sorted(sm.get("transfers") or [], key=lambda x: x[0]):
            net += u
            since, until = (list(when) + [None, None])[:2]
            span = (f"made between {fmt_time(since, '%d %b %H:%M')} and {fmt_time(until or t, '%d %b %H:%M')}; "
                    if since else "")
            rows.append({"t": t, "type": "deposit" if u > 0 else "withdrawal", "usdc": u, "net": net,
                         "what": span + ("found afterwards in the wallet's record (the bot stopped before "
                                         "its own check); taken out of the session's P&L"
                                         if since is None and len(when) >= 1 and sm.get("found_after") == u
                                         else "found by the bot: cash changed by more than the wallet's "
                                              "trades and rewards explain")})
    return rows, net


def fmt_day(d):
    """2026-12-04 -> "Fri 04 Dec 2026"."""
    try:
        return datetime.strptime(d, "%Y-%m-%d").strftime("%a %d %b %Y")
    except ValueError:
        return d


def equity_days(rows):
    """{panel day: (P&L change that day, equity at the day's last row)} from equity.csv rows
    [(epoch, cash, equity, pnl)]: each change between two rows counts on the later row's day (the
    P&L column, so deposits the bot found don't count). The first row's P&L counts on its day."""
    out = {}
    if rows:
        out[local_day(rows[0][0])] = (rows[0][3], rows[0][2])
    for (_t0, _c0, _e0, p0), (t1, _c1, e1, p1) in zip(rows, rows[1:]):
        d = local_day(t1)
        ch, _ = out.get(d, (0.0, e1))
        out[d] = (ch + p1 - p0, e1)
    return out


def daily_rows(sessions, received=None):
    """The Results "By day" table, newest first: per panel day (UTC-3) the trading P&L (the
    session P&L's change, which leaves out deposits the bot found, minus reward payouts that
    landed that day), rewards received for that day (Polymarket's day, UTC), fills and buys,
    time the bot ran and equity at the day's end. Total = trading + received (v1.57)."""
    days = {}

    def day(d):
        return days.setdefault(d, {"day": d, "eq_change": 0.0, "transfers": 0.0, "payouts": 0.0,
                                   "earned": 0.0, "received": 0.0, "fills": 0, "buys": 0, "end_equity": None,
                                   "run_secs": 0.0})
    for sm in sessions:
        eqd = dict(sm.get("eq_days") or {})
        # The session's P&L can differ from its rows' changes (a pre-v1.20 baseline without the
        # shares held, fixed in session_summary / all_sessions): the difference counts on its first day.
        if eqd and "pnl_base" in sm:
            first = min(eqd)
            fix = sm["pnl_base"] - sum(ch for ch, _ in eqd.values())
            eqd[first] = (eqd[first][0] + fix, eqd[first][1])
        for d, (ch, end) in eqd.items():
            x = day(d)
            x["eq_change"] += ch
            x["end_equity"] = end
        for t, u, *_ in sm.get("transfers") or []:
            day(local_day(t))["transfers"] += u
        for d, (n, b) in (sm.get("fill_days") or {}).items():
            day(d)["fills"] += n
            day(d)["buys"] += b
        for d, secs in (sm.get("run_days") or {}).items():
            day(d)["run_secs"] += secs
    earned = {}
    for sm in sessions:                       # a day's latest total (later sessions read it later)
        for d, v in (sm.get("paid_days") or {}).items():
            earned[d] = max(earned.get(d, 0.0), v)
    for d, v in earned.items():
        day(d)["earned"] = v
    for ts, u in received or []:
        if any(sm["start"] <= ts <= sm["end"] + 60 for sm in sessions):
            day(local_day(ts))["payouts"] += u     # cash the equity rows saw that day (not trading)
        day(payout_day(ts))["received"] += u       # for the day it was earned
    out = []
    for d in sorted(days, reverse=True):
        x = days[d]
        x["trading"] = x["eq_change"] - x["payouts"]
        x["total"] = x["trading"] + x["received"]          # v1.57: rewards received, not "earned"
        if any(abs(x[k]) >= 0.005 for k in ("trading", "received", "transfers")) or x["fills"]:
            out.append(x)
    return out


HISTORY_EVENTS = ("hedge_sell", "kill_sell", "position_stop_sell", "manual_close", "exit_sell", "fill", "quote",
                  "rewards", "rewards_markets")


_EVENT_CACHE = {}          # events file -> (bytes read, records): each reload reads only what is new


def history_events(profile):
    """The events the history and the cards use (how positions closed, quotes for the
    reward estimates, rewards paid), from every session (archived and current)."""
    files = []
    if os.path.isdir(profile.archive):
        files = [os.path.join(profile.archive, d, "events.jsonl") for d in sorted(os.listdir(profile.archive))]
    files.append(profile.events)
    out = []
    for path in files:
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        done, recs = _EVENT_CACHE.get(path, (0, []))
        if size < done:                       # a new session in the same folder: start over
            done, recs = 0, []
        if size > done:
            recs = list(recs)
            try:
                with open(path, "rb") as f:
                    f.seek(done)
                    chunk = f.read(size - done)
            except OSError:
                chunk = b""
            end = chunk.rfind(b"\n") + 1          # leave a half-written last line for next time
            for raw in chunk[:end].decode("utf-8", errors="replace").splitlines():
                if not any(f'"event": "{k}"' in raw for k in HISTORY_EVENTS):
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if rec.get("event") == "quote":    # only what the reward estimate needs
                    rec = {"event": "quote", "market": rec.get("market"), "ts": rec.get("ts"),
                           "est_reward_day": rec.get("est_reward_day")}
                rec["_epoch"] = to_epoch(rec.get("ts"))
                recs.append(rec)
            done += end
            _EVENT_CACHE[path] = (done, recs)
        out.extend(recs)
    return out


def wallet_address(profile):
    """The live wallet's public address, written by the bot when it starts live (wallet.json)."""
    addr = str(read_json(os.path.join(profile.dir, "wallet.json")).get("address") or "")
    return addr if addr.startswith("0x") and len(addr) == 42 else ""


def lifetime_paid(events):
    """Rewards Polymarket paid, per day, from every session's "rewards" events. Each event holds
    that day's total so far, so the latest one per day counts (the same day logged by two
    sessions is counted once)."""
    paid = {}
    for e in sorted((e for e in events if e.get("event") == "rewards"), key=lambda e: e.get("_epoch") or 0):
        paid[e.get("date", "?")] = paid_total(e.get("data"))
    return paid


def session_paid(events, start):
    """Rewards paid since `start` (this session), per day. Each "rewards" event holds that day's
    total so far, so a day's session amount is its latest reading minus what it stood at before
    the session: the last reading before `start`, else (on the start day itself) the session's
    first reading. Days before the start day don't count. {} when there is no session yet."""
    if start is None:
        return {}
    day0 = time.strftime("%Y-%m-%d", time.gmtime(start))
    before, after = {}, {}
    for e in sorted((e for e in events if e.get("event") == "rewards"), key=lambda e: e.get("_epoch") or 0):
        d, v = e.get("date", "?"), paid_total(e.get("data"))
        if (e.get("_epoch") or 0) < start:
            before[d] = v
        else:
            after.setdefault(d, []).append(v)
    out = {}
    for d, vals in after.items():
        if d < day0:
            continue
        base = before.get(d, vals[0] if d == day0 else 0.0)
        out[d] = max(0.0, vals[-1] - base)
    return out


def build_history(profile):
    """Closed trades and open positions for the Trade history tab, plus the numbers for
    the cards: rewards paid (all sessions and this one) and when this session started. Runs off
    the UI thread, when the panel opens and then every HIST_EVERY_S."""
    from rewards_bot import history as th
    out = {"at": time.time(), "closed": [], "open": [], "error": "", "source": "", "paid": {},
           "sessions": [], "start": None, "session_paid": {}, "received": None}
    try:
        events = history_events(profile)
        out["paid"] = lifetime_paid(events)
        try:
            out["sessions"] = all_sessions(profile)
        except Exception:
            pass
        out["start"] = session_start(profile, out["sessions"])
        out["session_paid"] = session_paid(events, out["start"])
        out["calib"] = reward_calibration(events)
        out["rewards_markets"] = rewards_by_market(events)
        out["est_markets"] = est_market_days(events)
        addr = wallet_address(profile)
        if not addr:
            out["error"] = "Start the live bot once so the panel learns the wallet address."
            return out
        activity = th.fetch_activity(addr)
        out["received"] = rewards_received(activity)
        out["flows"] = th.cash_flow_points(activity)
        trades = th.wallet_trades(activity)
        sales = [e for e in events if e.get("event") != "quote"]
        out["closed"], out["open"] = th.round_trips(trades, th.fetch_positions(addr), sales)
        th.reward_windows([e for e in events if e.get("event") == "quote"], out["closed"], out["open"])
        out["source"] = "from Polymarket's record of the wallet (trades by hand count too)"
    except Exception as e:
        out["error"] = f"could not load the trade history: {e}"[:200]
    return out


def all_sessions(profile):
    """Every session of a bot: the archived ones (oldest first) and the current one."""
    dirs = []
    if os.path.isdir(profile.archive):
        dirs = [os.path.join(profile.archive, d) for d in sorted(os.listdir(profile.archive))]
    dirs.append(profile.state_dir)
    out = []
    for d in dirs:
        if os.path.isdir(d):
            try:
                sm = session_summary(d)
            except Exception:
                sm = None
            if sm:
                sm["dir"] = d
                out.append(sm)
    # A session started (before v1.20) right after another one that still held shares, with a
    # baseline of the cash alone: its real start is what the last session ended with, otherwise
    # the shares show up as profit when they are sold.
    for prev, cur in zip(out, out[1:]):
        held_before = prev["end_equity"] - prev["end_cash"]
        if held_before > 0.5 and abs(cur["start_cash"] - prev["end_cash"]) < 0.05 \
                and abs(cur["start_equity"] - cur["start_cash"]) < 0.05:
            cur["pnl"] += cur["start_equity"] - prev["end_equity"]
            cur["start_equity"] = prev["end_equity"]
            cur["total"] = cur["pnl"] + cur["rewards"]
            cur["roi"] = cur["total"] / cur["start_equity"]
            if cur["per_h"] is not None:
                cur["per_h"] = cur["total"] / (cur["secs"] / 3600)
    split_rewards(out)
    for sm in out:
        sm["pnl_base"] = sm["pnl"]           # before exclude_payouts: what the By-day table splits
    return out


def split_rewards(sessions):
    """Give each session the rewards it earned. Polymarket reports a day's total so far, so a
    session that ran on a day already counted by an earlier session only gets what the total
    grew by since then (before v1.39 every session of a day showed the whole day)."""
    last = {}
    for s in sessions:
        days = s.get("paid_days") or {}
        earned = {d: max(0.0, v - last.get(d, 0.0)) for d, v in days.items()}
        for d, v in days.items():
            last[d] = max(last.get(d, 0.0), v)
        s["earned_days"] = earned
        s["rewards"] = sum(earned.values())
        s["total"] = s["pnl"] + s["rewards"]
        s["roi"] = s["total"] / s["start_equity"] if s["start_equity"] > 0 else None
        s["per_h"] = s["total"] / (s["secs"] / 3600) if s["secs"] >= 180 else None
    return sessions


def missed_transfers(sessions, flows):
    """v1.53: deposits/withdrawals the bot didn't catch (Dec 9: a $17.75 deposit 4 min before the bot
    was stopped and the session reset counted as +$17.75 of profit). Per session: the cash change
    minus what the wallet's own activity moved (`flows`: trades, rewards, redemptions) minus the
    transfers the bot logged. $1+ left over is money put in or taken out: shown as a transfer on
    the step where the cash jumped and taken out of that session's P&L and its day."""
    if not flows:
        return sessions
    flows = sorted(flows)
    times = [t for t, _ in flows]
    import bisect

    def moved(t0, t1):
        return sum(v for _, v in flows[bisect.bisect_right(times, t0):bisect.bisect_right(times, t1)])
    for s in sessions:
        pts = s.get("cash_pts") or []
        if len(pts) < 2:
            continue
        steps = [(t1, (c1 - c0) - moved(t0, t1)) for (t0, c0), (t1, c1) in zip(pts, pts[1:])]
        logged = sum(u for _t, u, *_ in s.get("transfers") or [])
        extra = round(sum(r for _, r in steps) - logged, 2)
        if abs(extra) < 1.0:
            continue
        at = max(steps, key=lambda x: x[1] * (1 if extra > 0 else -1))[0]
        s.setdefault("transfers", []).append((at, extra, None, None))
        s["found_after"] = extra
        s["deposits"] = s.get("deposits", 0.0) + extra
        s["pnl"] -= extra
        s["pnl_base"] = s.get("pnl_base", s["pnl"] + extra) - extra
        eqd = s.get("eq_days") or {}
        d = local_day(at)
        if d in eqd:
            eqd[d] = (eqd[d][0] - extra, eqd[d][1])
        s["total"] = s["pnl"] + s["rewards"]
        s["roi"] = s["total"] / s["start_equity"] if s["start_equity"] > 0 else None
        if s.get("per_h") is not None:
            s["per_h"] = s["total"] / (s["secs"] / 3600)
    return sessions


def exclude_payouts(sessions, received):
    """A reward payout lands in the wallet as cash, so a session's equity-based trading P&L
    counted it as profit (+$3.84 at midnight on Dec 4). Take payouts that arrived while a
    session ran back out of its trading P&L; they are counted as rewards."""
    for s in sessions:
        got = sum(u for ts, u in received or [] if s["start"] <= ts <= s["end"] + 60)
        if got:
            s["pnl"] -= got
            s["total"] = s["pnl"] + s["rewards"]
            s["roi"] = s["total"] / s["start_equity"] if s["start_equity"] > 0 else None
            s["per_h"] = s["total"] / (s["secs"] / 3600) if s["secs"] >= 180 else None
    return sessions


def count_received(sessions, tot=None):
    """v1.57: results count the rewards Polymarket actually sent (split_received) instead of what it
    reported as earned: Total = trading P&L + rewards received, for each session and the totals."""
    for s in list(sessions) + ([tot] if tot is not None else []):
        rec = s.get("received")
        if not isinstance(rec, (int, float)):
            continue
        s["total"] = s["pnl"] + rec
        base = s.get("start_equity") or 0
        s["roi"] = s["total"] / base if base > 0 else None
        s["per_h"] = s["total"] / (s["secs"] / 3600) if s.get("secs", 0) >= 180 else None
    if tot is not None:
        tot["won"] = sum(1 for x in sessions if x["total"] > 0.004)
        tot["lost"] = sum(1 for x in sessions if x["total"] < -0.004)
    return sessions


def payout_day(epoch):
    """The day a reward payout is for: Polymarket sends each day's rewards just after midnight UTC."""
    return time.strftime("%Y-%m-%d", time.gmtime(epoch - 6 * 3600))


def split_received(sessions, received):
    """Share each payout (received: [(epoch, usdc)]) over the sessions that earned that day, in
    proportion to what each earned. Returns what could not be matched to a session."""
    for s in sessions:
        s["received"] = 0.0
    left = 0.0
    for ts, usdc in received or []:
        day = payout_day(ts)
        w = [(s, (s.get("earned_days") or {}).get(day, 0.0)) for s in sessions]
        tot = sum(x for _, x in w)
        if tot <= 0:
            left += usdc
            continue
        for s, x in w:
            s["received"] += usdc * x / tot
    return left


def open_buy_fills(fills, wallet_open=None):
    """The buy fills whose shares are still held, newest first: [(fill, shares left, now price)].
    Sells close the oldest buys of the same market and token first. With the wallet's open
    positions (Trade history), a buy is kept only if the wallet still holds that token, so
    positions sold by hand, redeemed or closed while the panel was shut drop out too."""
    lots = {}
    for f in sorted(fills, key=lambda x: x.get("_epoch") or 0):
        key = (f.get("market"), str(f.get("token", "")).upper())
        size = f.get("size")
        if not isinstance(size, (int, float)) or size <= 0:
            continue
        side = str(f.get("side", "")).upper()
        if side == "BUY":
            lots.setdefault(key, []).append([f, float(size)])
        elif side == "SELL":
            left = float(size)
            q = lots.get(key) or []
            while left > 1e-6 and q:
                n = min(q[0][1], left)
                q[0][1] -= n
                left -= n
                if q[0][1] <= 0.01:
                    q.pop(0)
    held = None
    if wallet_open is not None:
        held = {(r.get("slug"), str(r.get("token", "")).upper()): r for r in wallet_open}
    out = []
    for key, q in lots.items():
        for f, n in q:
            if n <= 0.01:
                continue
            now = None
            if held is not None:
                r = held.get(key)
                if r is None:
                    continue
                now = r.get("now_price")
            out.append((f, round(n, 4), now))
    out.sort(key=lambda x: x[0].get("_epoch") or 0, reverse=True)
    return out


def open_position_rows(fills, wallet_open=None):
    """The Fills tab's rows: [{t, slug, token, size, buy, now, est_rewards}], newest first. From the
    wallet's open positions (Polymarket's record, so shares bought while the bot restarted or by
    hand show too); before that has loaded, from the bot's own fill log."""
    if wallet_open is not None:
        rows = [{"t": r.get("opened"), "slug": r.get("slug"), "token": str(r.get("token", "")).upper(),
                 "size": r.get("size") or 0.0, "buy": r.get("buy"), "now": r.get("now_price"),
                 "est_rewards": r.get("est_rewards")} for r in wallet_open]
    else:
        rows = [{"t": f.get("_epoch"), "slug": f.get("market"), "token": str(f.get("token", "")).upper(),
                 "size": n, "buy": f.get("price"), "now": now, "est_rewards": None}
                for f, n, now in open_buy_fills(fills)]
    rows.sort(key=lambda r: r.get("t") or 0, reverse=True)
    return rows


def exit_order_text(q, token):
    """Our resting sell of that token in the market's last quote ("sell 26 @ 0.29"), or "-"."""
    for o in (q.get("on_book") if isinstance(q.get("on_book"), list) else q.get("quotes")) or []:
        parts = str(o).split(" ")
        if len(parts) == 3 and parts[0] == "SELL" and parts[1] == token and "@" in parts[2]:
            n, _, px = parts[2].partition("@")
            return f"sell {n} @ {px}"
    return "-"


def rewards_received(activity):
    """Reward payouts Polymarket actually sent to the wallet: [(epoch, usdc)], oldest first, from
    the REWARD rows of the wallet's activity (one per day, sent just after midnight UTC)."""
    out = []
    for r in activity or []:
        if str(r.get("type", "")).upper() != "REWARD":
            continue
        try:
            usdc = float(r.get("usdc_size") if r.get("usdc_size") is not None else r.get("usdcSize") or 0)
            ts = float(r.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if usdc > 0:
            out.append((ts, usdc))
    return sorted(out)


def session_start(profile, sessions):
    """When the current session (the state folder since the last Reset session) started, from
    its first equity row; None before the bot has run in it."""
    here = os.path.normcase(os.path.abspath(profile.state_dir))
    for s in sessions or []:
        if os.path.normcase(os.path.abspath(s.get("dir", ""))) == here:
            return s.get("start")
    return None


def holds_summary(path):
    """Big-drop holds closed so far (holds.csv): (how many, $ saved vs the market sell at hold time)."""
    n, saved = 0, 0.0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            import csv
            for r in csv.DictReader(f):
                try:
                    saved += float(r.get("saved_vs_market_sell") or "")
                    n += 1
                except ValueError:
                    continue
    except OSError:
        pass
    return n, saved


def position_key(fill):
    """"slug|YES": how the panel and the bot name one held position (Fills tab actions)."""
    return f"{fill.get('market', '')}|{str(fill.get('token', '')).upper()}"


def sides_text(sides, why):
    """The Sides column: "YES + NO", or "YES only: NO min $17.60 > $4.73"."""
    if not sides or not isinstance(sides, str):
        return "-"
    return f"{sides}: {why}" if why else sides


def orders_table(data, now=None):
    """Rows for the Orders tab from the bot's state/open_orders.json, and the line above the table.
    Each row: (tag, values). Buys show the $ they tie up, sells the $ they bring at their price."""
    now = time.time() if now is None else now
    orders = (data or {}).get("orders") or []
    rows, buy_usd, sell_usd = [], 0.0, 0.0
    for o in orders:
        try:
            price, size, filled = float(o.get("price", 0)), float(o.get("size", 0)), float(o.get("filled", 0))
        except (TypeError, ValueError):
            continue
        left = max(0.0, size - filled)
        usd = left * price
        side = str(o.get("side", "?")).upper()
        if side == "BUY":
            buy_usd += usd
        else:
            sell_usd += usd
        try:
            created = float(o.get("created") or 0)
        except (TypeError, ValueError):
            created = 0.0
        try:
            expires = float(o.get("expires") or 0)
        except (TypeError, ValueError):
            expires = 0.0
        dist = o.get("dist_c")
        band = o.get("in_band")
        rows.append((side, (
            pretty_market(o.get("market")) + ("  (by hand)" if o.get("manual") else ""), o.get("token", "?"),
            side, f"{price:g}",
            f"{left:g}" + (f"  ({filled:g} of {size:g} filled)" if filled > 0 else ""),
            money(usd),
            f"{o['mid']:.3f}" if isinstance(o.get("mid"), (int, float)) else "-",
            f"{dist:g}c" if isinstance(dist, (int, float)) else "-",
            "-" if band is None or side == "SELL" else ("yes" if band else "no"),
            human_duration(now - created) if created > 0 else "-",
            human_duration(expires - now) if expires > now else "-")))
    at = (data or {}).get("at")
    if not data:
        head = "No open orders file yet. The bot writes its open orders here every cycle while it runs."
    else:
        head = (f"{len(rows)} open order{'s' if len(rows) != 1 else ''} on Polymarket"
                + (f" at {fmt_time(at, '%H:%M:%S')}" if at else "")
                + f":  {money(buy_usd)} in buys,  {money(sell_usd)} in sells."
                + "  Read from Polymarket each cycle, so this is what is really resting on the book."
                + "  Reward band: buys within the market's max spread of the mid earn rewards.")
        if at and now - float(at) > 120:
            head += f"  (Last written {human_duration(now - float(at))} ago: the bot may be stopped.)"
    return rows, head


def order_recs(data):
    """The order dicts behind orders_table's rows, in the same order (rows it skipped left out)."""
    out = []
    for o in (data or {}).get("orders") or []:
        try:
            float(o.get("price", 0)), float(o.get("size", 0)), float(o.get("filled", 0))
        except (TypeError, ValueError):
            continue
        out.append(o)
    return out


def order_request(slug, token, side, price, size, post_only=True):
    """The order-*.req body for New order, or an error message."""
    if not slug:
        return None, "Pick a market."
    try:
        price, size = float(str(price).strip()), float(str(size).strip())
    except ValueError:
        return None, "Price and shares must be numbers."
    if not 0 < price < 1:
        return None, "The price is per share, between 0 and 1 (e.g. 0.12)."
    if size <= 0:
        return None, "Shares must be above 0."
    token, side = str(token).upper(), str(side).upper()
    if token not in ("YES", "NO") or side not in ("BUY", "SELL"):
        return None, "Pick YES or NO and BUY or SELL."
    return {"market": slug, "token": token, "side": side, "price": round(price, 4), "size": round(size, 2),
            "post_only": bool(post_only)}, None


def open_card(from_quotes, hist, alive):
    """(value, P&L, positions, without a buy price) for the Open positions card. v1.54: the wallet's
    rows (Polymarket's price now, as the Fills tab) whenever they are loaded and priced, not only
    when the bot is stopped: a paused market logs no quotes, so its last quote's mid goes stale (Dec 9:
    RSA at its 0.035 low of an hour before showed -$5.05 where the Fills tab said -$0.40). The
    last quotes only while the wallet's record isn't loaded."""
    if hist is not None and not hist.get("error"):
        rows = [r for r in hist.get("open") or [] if r.get("pnl") is not None]
        if not alive or (rows and len(rows) == len(hist.get("open") or [])):
            n = len(hist.get("open") or [])
            return sum(r["value"] for r in rows), sum(r["pnl"] for r in rows), n, n - len(rows)
    return from_quotes


def hist_trading(h, markets=None, since=None):
    """Trading P&L of the wallet from the Trade history: closed trades (with `since`, only those
    closed from then on) plus what the open positions would make at their price now
    (Polymarket's, else our last mid). None if a position has no price yet."""
    total = sum(r["pnl"] for r in h["closed"] if since is None or (r.get("closed") or 0) >= since)
    for r in h["open"]:
        px = r.get("now_price")
        if px is None and markets:
            mid = ((markets.get(r["slug"]) or {}).get("quote") or {}).get("mid")
            if isinstance(mid, (int, float)):
                px = mid if r["token"] == "YES" else 1 - mid
        if px is None:
            return None
        total += r["size"] * (px - r["buy"])
    return total


def roi_rates(profit, equity, pnl, secs, bankroll):
    """ROI per day and per month (30 days, a straight projection) from the profit so far over the
    run time, on the money the bot started with (equity - P&L, else the bankroll setting).
    (day, month, base, profit), or None before a few minutes of running."""
    if not isinstance(profit, (int, float)) or secs < 180:
        return None
    base = (equity - pnl) if isinstance(equity, (int, float)) and isinstance(pnl, (int, float)) \
        and equity - pnl > 0 else bankroll
    if not base or base <= 0:
        return None
    day = profit / base / (secs / 86400)
    return day, day * 30, base, profit


class RunClock:
    """Total time the bot has been running in this test, from the equity.csv rows it writes
    every cycle. Gaps longer than GAP_S (bot stopped, PC asleep) are not
    counted, so restarts add up like the arbitrage panel's "Total run time". Works with every
    bot version, including ones already running. Read incrementally."""
    GAP_S = 180.0

    def __init__(self, path):
        self.path = path
        self.reset()

    def reset(self):
        self.offset = 0
        self.partial = b""
        self.last = None
        self.secs = 0.0
        self.runs = 0
        self.run_start = None
        self.first = None              # when this session's first row was written (its start)

    def update(self):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            if self.offset:
                self.reset()
            return
        if size < self.offset:
            self.reset()
        if size == self.offset:
            return
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = self.partial + f.read()
            self.offset = f.tell()
        lines = data.split(b"\n")
        self.partial = lines.pop()
        for raw in lines:
            ts = raw.split(b",", 1)[0].decode("ascii", "replace").strip()
            if not ts or ts == "ts":
                continue
            ep = to_epoch(ts)
            if not ep:
                continue
            if self.first is None:
                self.first = ep
            if self.last is not None and 0 <= ep - self.last <= self.GAP_S:
                self.secs += ep - self.last
            else:
                self.runs += 1
                self.run_start = ep
            self.last = ep

    def current_run(self):
        """Seconds of the latest run (up to its last row)."""
        return (self.last - self.run_start) if self.last and self.run_start else 0.0


def describe(rec):
    """One event -> (time, event, market, details) for the event log."""
    ev = rec.get("event", "?")
    skip = {"ts", "event", "market", "_epoch"}
    if ev == "start":
        which = "markets picked by the scanner" if rec.get("auto_markets") else \
            f"{len(rec.get('markets') or [])} markets from markets.json"
        return (fmt_time(rec["_epoch"]), "Started", "", f"mode {rec.get('mode', '?')}, {which}")
    if ev == "scan":
        picks = rec.get("picks") or []
        return (fmt_time(rec["_epoch"]), "Market scan", "",
                f"{rec.get('seen', 0)} markets, {rec.get('books', 0)} books read in "
                f"{rec.get('took_s', '?')}s, picked {len(picks)}: " + "; ".join(picks))
    if ev == "quote":
        details = ", ".join(rec.get("quotes") or []) or "no quotes"
        details += f"   (mid {rec.get('mid')}, est. ${rec.get('est_reward_day', 0)}/day)"
    elif ev == "fill":
        details = (f"{rec.get('side')} {rec.get('size')} {rec.get('token')} @ "
                   f"{rec.get('price') if rec.get('price') is not None else '?'}")
        if ev == "fill" and rec.get("held") is not None:
            details += f"   (now holding {rec['held']:g})"
    elif ev == "position_stop":
        details = (f"{rec.get('token')} {rec.get('size')} bought at {rec.get('entry')}: bid "
                   f"{rec.get('bid')} reached the stop {rec.get('stop')} ({rec.get('rule')}), "
                   f"loss about {money(rec.get('loss'), True)}; selling at market, no buys here for 30 min")
    elif ev == "fill_seen":
        details = (f"{rec.get('side')} {rec.get('size')} {rec.get('token')} @ {rec.get('price')}: "
                   f"seen on the live feed, acting now")
    elif ev == "feed":
        what = {"market": "prices", "user": "our fills"}.get(rec.get("feed"), rec.get("feed", ""))
        details = (f"live {what} feed connected ({rec.get('watching', 0)} watched)" if rec.get("connected")
                   else f"live {what} feed down: {rec.get('error', '')}; using the REST checks meanwhile")
    elif ev == "hedge":
        details = (f"{rec.get('token')} {rec.get('size')} bought at {rec.get('entry')} not sold at "
                   f"entry + 1c within {rec.get('held_min')} min: selling at the bid {rec.get('bid')} "
                   f"({money(rec.get('result'), True) if rec.get('result') is not None else '?'}), "
                   f"then no new buys there for the hedge cooldown (Rules)")
    elif ev in ("deposit", "withdrawal"):
        details = (f"{money(abs(rec.get('usdc') or 0))} {'added to' if ev == 'deposit' else 'taken from'} the "
                   f"wallet (total {money(rec.get('total'), True)}): not counted as profit or loss")
    elif ev == "hedge_held":
        details = (f"{rec.get('token')} {rec.get('size')} bought at {rec.get('entry')}, bid {rec.get('bid')} "
                   f"({(rec.get('drop') or 0):.0%} under): not selling at market; resting sell stays, "
                   f"market sell at {rec.get('until', '?')} if still held, no buys there meanwhile")
    elif ev == "hold_result":
        sv = rec.get("saved_vs_market_sell")
        details = (f"{rec.get('token')} {rec.get('size')}: closed at {rec.get('exit_price')} ({rec.get('exit_from')}) "
                   f"vs {rec.get('bid_at_hold')} the market sell would have paid: "
                   f"{money(sv, True) if sv is not None else '?'} after {rec.get('held_min')} min")
    elif ev == "no_hedge":
        held = rec.get("positions") or []
        details = ("holding by hand, no automatic sells: " + "; ".join(
            f"{pretty_market(k.rpartition('|')[0])} {k.rpartition('|')[2]}" for k in held)) if held \
            else "every position back to normal hedging"
    elif ev == "small_exit":
        details = (f"{rec.get('token')} {rec.get('size')} bought at {rec.get('entry')}: under the 5-share order "
                   f"minimum, so no resting sell; selling at the bid {rec.get('bid')} (entry + exit edge)")
    elif ev == "market_blocked":
        details = "blocked by hand (Avoid this market): no new buys; shares held are still sold"
    elif ev == "stop_loss_cleared":
        details = (f"started again after the stop-loss: the limit (-{money(rec.get('max_loss'))}) now counts "
                   f"from the P&L at this moment ({money(rec.get('pnl'), True)})")
    elif ev == "stop_loss_done":
        details = "nothing held any more: the bot stops (press Start to trade again)"
    elif ev == "STOP_LOSS":
        details = (f"equity {money(rec.get('equity'))}, P&L {money(rec.get('pnl'), True)}: all orders cancelled, "
                   f"no new buys; shares held are still sold (exit sell, hedge, big-drop hold), then the bot "
                   f"stops")
    elif ev in ("kill_sell", "position_stop_sell", "hedge_sell", "manual_close", "exit_sell"):
        if rec.get("ok"):
            avg = rec.get("avg_price")
            details = (f"sold {rec.get('size')} {rec.get('outcome', '')} at "
                       f"{avg if avg is not None else 'market'} (price before {rec.get('price_before', '?')})")
        else:
            resp = rec.get("resp")
            why = rec.get("error") or (resp.get("errorMsg") if isinstance(resp, dict) else None) or resp
            details = f"NOT sold {rec.get('size', '')} {rec.get('outcome', '')}: {why}"
        if rec.get("seconds") is not None:
            details += f", {rec['seconds']}s"
    else:
        details = ", ".join(f"{k}={v}" for k, v in rec.items() if k not in skip)
    names = {"skip": "Skipped", "pulled": "Orders pulled", "fill": "Fill",
             "STOP_LOSS": "STOP-LOSS", "baseline": "Baseline set",
             "step_error": "Error", "book_error": "Book error", "info_error": "Info error",
             "paused": "Paused", "resumed": "Resumed", "stop_requested": "Stop requested",
             "run_for_elapsed": "Run time reached", "shutdown": "Shutdown", "quote": "Quote",
             "post_failed": "Order rejected", "rewards": "Rewards (Polymarket)",
             "exit_only": "Selling off", "dropped": "Dropped", "scan_error": "Scan error",
             "kill_switch": "KILL SWITCH", "kill_sell": "Kill: market sell",
             "replaced": "Replaced (can't quote)", "settings_changed": "Settings changed", "rules_changed": "Rules changed", "settings_error": "Settings NOT applied",
             "position_stop": "POSITION STOP", "position_stop_sell": "Position stop: market sell",
             "hedge": "Hedge after fill", "hedge_sell": "Hedge: market sell", "kill_done": "Kill: done",
             "buy_filled_wait": "Buy filled, waiting", "fill_seen": "Fill (live feed)", "feed": "Live feed",
             "feed_check_error": "Live feed error", "manual_close": "Closed by hand: market sell",
             "deposit": "Deposit", "withdrawal": "Withdrawal", "no_hedge": "Don't hedge",
             "hedge_held": "Big drop: holding", "hold_result": "Big-drop hold: result",
             "small_exit": "Small position: sell at +1c", "exit_sell": "Exit: sold at +1c",
             "market_blocked": "Market blocked", "stop_loss_cleared": "Stop-loss cleared",
             "stop_loss_done": "Stop-loss: all sold"}
    return (fmt_time(rec["_epoch"]), names.get(ev, ev), pretty_market(rec["market"])
            if rec.get("market") else "", localize_text(details))


# ---------------------------- the window -------------------------------------
class Panel:
    COLORS = {"running": "#1e8e3e", "paused": "#d97706", "starting": "#1a73e8",
              "stopping": "#1a73e8", "stopped": "#5f6368", "crashed": "#c5221f",
              "external": "#1e8e3e", "stale": "#c5221f", "stop_loss": "#c5221f",
              "stop_exit": "#c5221f", "setup": "#1a73e8"}
    GREEN, RED, GREY = "#1e8e3e", "#c5221f", "#5f6368"

    def __init__(self, app, parent, profile):
        self.app = app
        self.root = app.root
        self.p = profile
        self.status = {}
        self.external = []            # bots started outside the panel (PowerShell)
        self.external_checked = 0.0
        self.external_busy = False
        self.stop_requested_at = None
        self.feed = EventFeed(self.p.events)
        self.clock = RunClock(self.p.equity)
        self.records = deque(maxlen=MAX_ROWS * 4)
        self.mode = "stopped"
        self.fills_shown = 0
        self.setting_up = False
        self.proc = None
        self.dock = docker_runner.Watcher()      # Live tab in Docker behind Mullvad (LIVE_IN_DOCKER)
        self.font = app.font
        root = parent

        # ---- status header (same layout as the scanner panel) ----
        top = ttk.Frame(root, padding=(16, 10, 16, 6))
        top.pack(fill="x")
        self.state_lbl = tk.Label(top, text="...", font=(self.font, 20, "bold"), anchor="w")
        self.state_lbl.pack(fill="x")
        self.detail_lbl = ttk.Label(top, text="", font=(self.font, 10), anchor="w")
        self.detail_lbl.pack(fill="x", pady=(2, 0))
        self.log_lbl = ttk.Label(top, text="", foreground=self.GREY, anchor="w")
        self.log_lbl.pack(fill="x", pady=(2, 0))

        # ---- buttons ----
        btns = ttk.Frame(root, padding=(16, 6))
        btns.pack(fill="x")
        # Start / Pause / Stop / Kill switch in a 2x2 grid, with the run time and ROI beside it
        grid2 = ttk.Frame(btns)
        grid2.pack(side="left", anchor="n")
        self.start_btn = ttk.Button(grid2, text="▶  Start", style="Big.TButton", command=self.start)
        self.pause_btn = ttk.Button(grid2, text="❚❚  Pause", style="Big.TButton",
                                    command=self.toggle_pause)
        self.stop_btn = ttk.Button(grid2, text="■  Stop", style="Big.TButton", command=self.stop)
        self.start_btn.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=(0, 8))
        self.pause_btn.grid(row=0, column=1, sticky="nsew", pady=(0, 8))
        self.stop_btn.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        grid2.columnconfigure(0, weight=1, uniform="btn")
        grid2.columnconfigure(1, weight=1, uniform="btn")
        self.kill_btn = None
        self.kill_pending = False
        self.kill_file_at = 0.0
        if "Live (REAL MONEY)" in profile.modes:
            self.kill_btn = tk.Button(grid2, text="Kill switch", command=self.kill_switch,
                                      bg="#c5221f", fg="white", activebackground="#a50e0e",
                                      activeforeground="white", relief="raised", bd=2,
                                      font=(app.font, 11, "bold"), padx=12, pady=8)
            self.kill_btn.grid(row=1, column=1, sticky="nsew")
        rate = tk.Frame(btns, highlightthickness=1, highlightbackground="#dadce0", padx=10, pady=4)
        rate.pack(side="left", anchor="n", padx=(12, 0))
        self.rt_val, self.roi_day, self.roi_month = [], [], []
        for r, title in enumerate(("Run time", "ROI / day", "ROI / month")):
            tk.Label(rate, text=title, fg=self.GREY, font=(app.font, 9), anchor="w").grid(
                row=r, column=0, sticky="w", padx=(0, 10))
            val = tk.Label(rate, text="-", font=(app.font, 13, "bold"), anchor="w")
            val.grid(row=r, column=1, sticky="w")
            (self.rt_val, self.roi_day, self.roi_month)[r].append(val)
        self.rt_val, self.roi_day, self.roi_month = self.rt_val[0], self.roi_day[0], self.roi_month[0]
        self.rt_sub = tk.Label(rate, text="", fg=self.GREY, font=(app.font, 8), anchor="w")
        self.rt_sub.grid(row=0, column=2, sticky="w", padx=(8, 0))
        tk.Label(rate, text="est.", fg=self.GREY, font=(app.font, 8), anchor="w").grid(
            row=2, column=2, sticky="w", padx=(8, 0))
        self.roi_sub = tk.Label(rate, text="", fg=self.GREY, font=(app.font, 8), anchor="w",
                                justify="left")
        self.roi_sub.grid(row=3, column=0, columnspan=3, sticky="w")
        opts = ttk.Frame(btns)
        opts.pack(side="left", padx=(12, 0))
        row = 0
        self.mode_var = tk.StringVar(value=profile.modes[0])
        self.mode_box = None
        if len(profile.modes) > 1:            # the Live tab has one mode: no box to pick it
            ttk.Label(opts, text="Mode:").grid(row=row, column=0, sticky="e", padx=(0, 4))
            self.mode_box = ttk.Combobox(opts, textvariable=self.mode_var, state="readonly",
                                         values=profile.modes, width=20)
            self.mode_box.grid(row=row, column=1, pady=(0, 4))
            row += 1
        # v1.59: no "Run for" box: the bot runs until Stop (the box is kept, not shown)
        self.duration = tk.StringVar(value="Until I press Stop")
        self.duration_box = ttk.Combobox(opts, textvariable=self.duration, state="readonly",
                                         values=list(DURATIONS), width=20)
        self.duration.trace_add("write", lambda *_: self.schedule_push())
        self.push_after = None
        self.pushed_duration = self.duration.get()
        self.bank_box = self.stop_box = self.pstop_box = self.markets_box = self.hedge_box = self.back_box = None
        if profile.sizable:
            saved = self.load_choice()
            self.bank_var = tk.StringVar(value=saved["bankroll"])
            self.stop_var = tk.StringVar(value=saved["stop_loss"])
            self.pstop_var = tk.StringVar(value=saved["position_stop"])
            self.markets_var = tk.StringVar(value=saved["max_markets"])
            self.hedge_var = tk.StringVar(value=saved["hedge"])
            self.back_var = tk.StringVar(value=saved["back"])
            self.pushed_duration = self.duration.get()
            for i, (label, var, values, hint) in enumerate([
                    ("Bankroll:", self.bank_var,
                     ([WHOLE_BALANCE] if "Live (REAL MONEY)" in profile.modes else [])
                     + ["$25", "$50", "$100", "$200"],
                     "or type an amount"),
                    ("Stop-loss:", self.stop_var, ["10%", "5%", "15%", "20%", "$2", "$5"],
                     "type % or $"),
                    ("Position stop:", self.pstop_var, [POSITION_STOP_OFF, "5c", "10c", "30%", "50%"],
                     "per fill: off, 5c or 30%"),
                    ("Max markets:", self.markets_var, ["2", "3", "4", "5", "6", "8"],
                     "best $/day per $ gets most"),
                    ("Hedge after:", self.hedge_var, HEDGE_CHOICES,
                     "type any minutes (or 2h): then sell at market"),
                    ("Back off:", self.back_var, ["off", "1 tick", "2 ticks"],
                     "behind best bid: fewer fills")]):
                r = row + 1 + i
                ttk.Label(opts, text=label).grid(row=r, column=0, sticky="e", padx=(0, 4))
                box = ttk.Combobox(opts, textvariable=var, width=20, values=values)
                box.grid(row=r, column=1, pady=(4, 0))
                ttk.Label(opts, text=hint, foreground=self.GREY).grid(
                    row=r, column=2, sticky="w", padx=(6, 0))
                var.trace_add("write", lambda *_: (self.apply_choice(), self.schedule_push()))
                if i == 0:
                    self.bank_box = box
                elif i == 1:
                    self.stop_box = box
                elif i == 2:
                    self.pstop_box = box
                elif i == 3:
                    self.markets_box = box
                elif i == 4:
                    self.hedge_box = box
                else:
                    self.back_box = box
            self.apply_choice()
        # Reset session / Open folder / Open log sit in the window's top bar, next to Update…,
        # and act on the tab that is open (App.tab_buttons).

        # ---- P&L cards ----
        cards = ttk.Frame(root, padding=(16, 8, 16, 0))
        cards.pack(fill="x")
        self.cards = {}
        for i, (key, title) in enumerate([("equity", "Equity (cash + positions)"),
                                          ("trading", "Trading P&L"),
                                          ("rewards", "Rewards earned"),
                                          ("total", "Total P&L"),
                                          ("open", "Open positions"),
                                          ("stop", "Stop-loss room left")]):
            box = tk.Frame(cards, highlightthickness=1, highlightbackground="#dadce0",
                           padx=12, pady=5)
            row, col = divmod(i, 3)                 # two rows of three
            box.grid(row=row, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0),
                     pady=(0 if row == 0 else 6, 0))
            cards.columnconfigure(col, weight=1, uniform="cards")
            tk.Label(box, text=title, fg=self.GREY, font=(self.font, 9), anchor="w").pack(fill="x")
            val = tk.Label(box, text="-", font=(self.font, 15, "bold"), anchor="w")
            val.pack(fill="x")
            sub = tk.Label(box, text="", fg=self.GREY, font=(self.font, 9), anchor="w",
                           justify="left", wraplength=250)
            sub.pack(fill="x")
            self.cards[key] = (val, sub)
        self.stop_bar = ttk.Progressbar(self.cards["stop"][0].master, maximum=100, value=100)
        self.stop_bar.pack(fill="x", pady=(4, 0))

        # ---- tabs ----
        nb = ttk.Notebook(root, padding=(16, 10, 16, 12))
        nb.pack(fill="both", expand=True)
        self.nb = nb

        # markets
        mk = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(mk, text="  Markets  ")
        cols = [("market", "Market", 250), ("status", "Status", 170), ("mid", "Mid", 50),
                ("yes", "Yes held", 62), ("no", "No held", 62), ("orders", "Our orders", 200),
                ("sides", "Sides", 190),
                ("cost", "Order cost", 80), ("min", "Min shares", 75), ("share", "Est. share", 72),
                ("day", "Est$/day", 70), ("roi", "1d ROI%", 62), ("pool", "Pool $/day", 78),
                ("vol", "Vol 24h", 75), ("depth", "Depth ±5c", 75), ("exit2", "Exit ±2c", 70),
                ("exit1", "Exit ±1c", 70), ("age", "Age", 55)]
        self.mk_tree = self.make_tree("markets", mk, cols, right=("mid", "yes", "no", "cost", "min", "share", "day",
                                                                  "roi", "pool", "vol", "depth", "exit2", "exit1",
                                                                  "age"),
                                      stretch=("orders", "market"))
        self.mk_tree.tag_configure("quoting", foreground=self.GREEN)
        self.mk_tree.tag_configure("skipped", foreground=self.GREY)
        self.mk_tree.tag_configure("pulled", foreground="#d97706")
        self.mk_tree.tag_configure("old", foreground="#9aa0a6")
        self.mk_tree.tag_configure("total", font=(self.font, 9, "bold"), background="#f1f3f4")
        self.mk_empty = ttk.Label(self.mk_tree, text="No market activity yet. Press Start.",
                                  foreground=self.GREY)

        # fills
        fl = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(fl, text="  Fills  ")
        fbar = ttk.Frame(fl)
        fbar.pack(fill="x", pady=(0, 4))
        ttk.Label(fbar, text="Select a position, then:", foreground=self.GREY).pack(side="left")
        self.close_btn = ttk.Button(fbar, text="Close position (sell now)", command=self.close_position)
        self.close_btn.pack(side="left", padx=(8, 0))
        self.hold_btn = ttk.Button(fbar, text="Don't hedge (keep holding)", command=self.toggle_no_hedge)
        self.hold_btn.pack(side="left", padx=(6, 0))
        ttk.Button(fbar, text="Avoid this market", command=lambda: self.avoid_market(self.fill_tree)).pack(
            side="left", padx=(6, 0))
        ttk.Label(fbar, text="Kill switch and stop-loss still apply to held positions.",
                  foreground=self.GREY).pack(side="left", padx=(10, 0))
        self.holds_lbl = ttk.Label(fbar, text="", foreground="#2563eb")
        self.holds_lbl.pack(side="right")
        # "nowpx", not "now": panels from v1.45 saved an 883 px width for an old text column "now",
        # which pushed the current price off screen (Dec 8).
        cols = [("time", "Bought", 115), ("market", "Market", 290), ("token", "Token", 50),
                ("size", "Shares", 60), ("price", "Buy price", 65), ("nowpx", "Price now", 70), ("cost", "Cost", 65),
                ("value", "Value", 65), ("pnl", "P&L", 65), ("pnlpct", "P&L %", 60),
                ("rew", "Est. rewards", 80), ("held", "Held for", 70), ("exit", "Exit order", 105),
                ("auto", "Auto-sell", 300)]
        self.fill_tree = self.make_tree("fills", fl, cols, right=("size", "price", "nowpx", "cost", "value", "pnl",
                                                                  "pnlpct", "rew", "held"),
                                        stretch=("market", "auto"))
        self.fill_recs = {}
        self.fill_tree.tag_configure("BUY", foreground=self.GREEN)
        self.fill_tree.tag_configure("SELL", foreground=self.RED)
        self.fill_tree.tag_configure("held", foreground="#2563eb")
        self.fill_tree.bind("<<TreeviewSelect>>", lambda _e: self.sync_fill_buttons(), add="+")
        self.fill_tree.tag_configure("win", foreground=self.GREEN)
        self.fill_tree.tag_configure("loss", foreground=self.RED)
        self.fill_empty = ttk.Label(self.fill_tree, text="No open positions. Closed trades are in the "
                                    "Trade history tab.", foreground=self.GREY)

        # orders: what Polymarket really has resting for the bot
        orf = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(orf, text="  Orders  ")
        obar = ttk.Frame(orf)
        obar.pack(fill="x", pady=(0, 4))
        ttk.Label(obar, text="Select an order, then:", foreground=self.GREY).pack(side="left")
        self.ocancel_btn = ttk.Button(obar, text="Cancel order", command=self.cancel_order)
        self.ocancel_btn.pack(side="left", padx=(8, 0))
        self.oclose_btn = ttk.Button(obar, text="Close position (sell now)",
                                     command=lambda: self.close_position(self.selected_order()))
        self.oclose_btn.pack(side="left", padx=(6, 0))
        self.ohold_btn = ttk.Button(obar, text="Don't hedge (keep holding)",
                                    command=lambda: self.toggle_no_hedge(self.selected_order()))
        self.ohold_btn.pack(side="left", padx=(6, 0))
        ttk.Button(obar, text="Avoid this market", command=lambda: self.avoid_market(self.ord_tree)).pack(
            side="left", padx=(6, 0))
        ttk.Button(obar, text="New order…", command=self.new_order).pack(side="right")
        self.ord_lbl = ttk.Label(orf, text="", anchor="w")
        self.ord_lbl.pack(fill="x", pady=(0, 4))
        cols = [("market", "Market", 330), ("token", "Token", 55), ("side", "Side", 50), ("price", "Price", 60),
                ("shares", "Shares open", 150), ("usd", "$ value", 75), ("mid", "Mid", 60),
                ("dist", "From mid", 70), ("band", "Reward band", 85), ("age", "Age", 80),
                ("exp", "Expires in", 80)]
        self.ord_tree = self.make_tree("orders", orf, cols, right=("price", "shares", "usd", "mid", "dist", "age",
                                                                    "exp"), stretch=("market",))
        self.ord_tree.tag_configure("BUY", foreground=self.GREEN)
        self.ord_tree.tag_configure("SELL", foreground=self.RED)
        self.ord_tree.tag_configure("manual", foreground="#2563eb")
        self.ord_tree.bind("<<TreeviewSelect>>", lambda _e: self.sync_order_buttons(), add="+")
        self.ord_empty = ttk.Label(self.ord_tree, text="No open orders.", foreground=self.GREY)
        self.ord_mtime = None
        self.ord_recs = {}
        self.sync_order_buttons()

        # scanner
        scf = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(scf, text="  Scanner  ")
        self.scan_lbl = ttk.Label(scf, text="", anchor="w")
        self.scan_lbl.pack(fill="x", pady=(0, 4))
        cols = [("pick", "", 26), ("market", "Market", 330), ("day", "Est. $/day", 85),
                ("loss", "Exp. loss/day", 90), ("score", "Score $/day", 85), ("sells", "Sells/day (history)", 115),
                ("cost", "Order cost", 80), ("share", "Est. share", 75), ("pool", "Pool $/day", 80),
                ("min", "Min shares", 75), ("mincost", "Min cost", 70), ("mid", "Mid", 55),
                ("vol", "Vol 24h", 80), ("depth", "Depth ±5c", 75), ("sides", "Sides", 190),
                ("age", "Age", 55), ("swing", "Swing 1h", 70), ("end", "Ends", 90)]
        self.scan_tree = self.make_tree("scanner", scf, cols, right=("day", "loss", "score", "sells", "cost", "share", "pool", "min",
                                                          "mincost", "mid", "vol", "depth", "age", "swing"),
                                        stretch=("market",))
        self.scan_tree.tag_configure("picked", foreground=self.GREEN)
        self.scan_tree.tag_configure("toobig", foreground="#d97706")
        self.scan_empty = ttk.Label(self.scan_tree, text="No scan yet. The bot scans when it starts "
                                    "and then every SCAN_EVERY_MIN minutes.", foreground=self.GREY)
        self.scan_mtime = None

        # trade history
        thf = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(thf, text="  Trade history  ")
        hbar = ttk.Frame(thf)
        hbar.pack(fill="x", pady=(0, 4))
        ttk.Button(hbar, text="Avoid this market", command=lambda: self.avoid_market(self.hist_tree)).pack(
            side="right")
        self.blocked_btn = ttk.Button(hbar, text="Blocked markets…", command=self.show_blocked)
        self.blocked_btn.pack(side="right", padx=(0, 6))
        nb_blocked = read_json(os.path.join(self.p.dir, "blocked_markets.json"))
        if isinstance(nb_blocked, dict) and nb_blocked:
            self.blocked_btn.config(text=f"Blocked markets ({len(nb_blocked)})…")
        self.hist_lbl = ttk.Label(hbar, text="Loading...", anchor="w")
        self.hist_lbl.pack(side="left", fill="x")
        cols = [("closed", "Closed", 120), ("market", "Market", 320), ("token", "Token", 55),
                ("shares", "Shares", 65), ("buy", "Bought at", 70), ("how", "How it ended", 190),
                ("sell", "Sold at", 70), ("held", "Held for", 80), ("pnl", "P&L", 80),
                ("rew", "Est. rewards", 85)]
        self.hist_tree = self.make_tree("history", thf, cols, right=("shares", "buy", "sell", "held", "pnl",
                                                                     "rew"),
                                        stretch=("market", "how"))
        self.hist_tree.tag_configure("win", foreground=self.GREEN)
        self.hist_tree.tag_configure("loss", foreground=self.RED)
        self.hist_tree.tag_configure("open", foreground="#2563eb")
        self.hist_empty = ttk.Label(self.hist_tree, text="No closed trades yet.", foreground=self.GREY)
        self.hist = None
        self.hist_new = None
        self.hist_busy = False
        self.hist_at = 0.0

        # events
        evf = ttk.Frame(nb, padding=(0, 6, 0, 0))
        nb.add(evf, text="  Event log  ")
        bar = ttk.Frame(evf)
        bar.pack(fill="x", pady=(0, 4))
        ttk.Label(bar, text="Newest first", font=(self.font, 10, "bold")).pack(side="left")
        self.show_quotes = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Show every quote cycle", variable=self.show_quotes,
                        command=self.rebuild_events).pack(side="right")
        cols = [("time", "Time", 130), ("event", "Event", 130), ("market", "Market", 300),
                ("details", "Details", 520)]
        self.ev_tree = self.make_tree("events", evf, cols, right=(), stretch=("details",))
        self.ev_tree.tag_configure("bad", foreground=self.RED)
        self.ev_tree.tag_configure("good", foreground=self.GREEN)
        self.ev_tree.tag_configure("quiet", foreground="#9aa0a6")

        # Rules open in their own window from the Rules button next to Update… (v1.41)
        self.rules_win = None

        self.load_events()
        self.refresh_external(force=True)
        self.tick()

    def open_rules(self):
        """The Rules window (one at a time): every rule the bot uses, editable."""
        if not self.p.sizable:
            return
        if self.rules_win is not None and self.rules_win.winfo_exists():
            self.rules_win.deiconify()
            self.rules_win.lift()
            self.rules_win.focus_force()
            return
        win = tk.Toplevel(self.app.root)
        win.title(f"Rules - {self.p.title} bot")
        win.geometry("1180x760")
        frame = ttk.Frame(win, padding=(16, 12, 16, 12))
        frame.pack(fill="both", expand=True)
        self.build_rules(frame)

        def close():
            self.rules_fixed = None
            self.rules_win = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)
        self.rules_win = win

    def build_rules(self, frame):
        """Every rule the bot uses, with on/off and values. Saved in rules.json next to the bot's
        files; the bot reads them when it starts."""
        top = ttk.Frame(frame)
        top.pack(fill="x", pady=(0, 4))
        self.rules_lbl = ttk.Label(top, text="Changes apply the next time you press Start.",
                                   foreground=self.GREY)
        self.rules_lbl.pack(side="left")
        ttk.Button(top, text="Reset to defaults", command=self.reset_rules).pack(side="right")
        ttk.Button(top, text="Save", command=self.save_rules).pack(side="right", padx=(0, 8))
        outer = ttk.Frame(frame)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        canvas.bind("<Enter>", lambda e: canvas.bind_all(
            "<MouseWheel>", lambda ev: canvas.yview_scroll(int(-ev.delta / 120) or (-1 if ev.delta > 0 else 1), "units")))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        rules = load_rules(self.p.dir)
        self.rule_vars = {}
        row, group = 0, None
        for name, g, label, kind, _d, _on, off, hint in RULES:
            if g != group:
                group = g
                ttk.Label(inner, text=g, font=(self.font, 11, "bold")).grid(
                    row=row, column=0, columnspan=4, sticky="w", pady=(10 if row else 0, 2))
                row += 1
            r = rules[name]
            on = tk.BooleanVar(value=bool(r.get("on", True)))
            val = None
            if kind == "flag" or (off is not None and kind != "terms"):
                ttk.Checkbutton(inner, variable=on).grid(row=row, column=0, sticky="w")
            ttk.Label(inner, text=label).grid(row=row, column=1, sticky="w", padx=(0, 10))
            if kind == "terms":
                val = tk.Text(inner, height=5, width=44, font=("Consolas" if WINDOWS else "TkFixedFont", 9),
                              wrap="none")
                val.insert("1.0", str(r.get("value") or ""))
                val.grid(row=row, column=2, sticky="w", pady=2)
            elif kind != "flag":
                val = tk.StringVar(value=f"{float(r.get('value')):g}")
                ttk.Entry(inner, textvariable=val, width=10).grid(row=row, column=2, sticky="w")
            ttk.Label(inner, text=hint, foreground=self.GREY, wraplength=300, justify="left").grid(
                row=row, column=3, sticky="w", padx=(10, 0))
            self.rule_vars[name] = (on, val, kind)
            row += 1
        ttk.Label(inner, text="Set in the boxes above the cards", font=(self.font, 11, "bold")).grid(
            row=row, column=0, columnspan=4, sticky="w", pady=(10, 2))
        row += 1
        self.rules_fixed = ttk.Label(inner, text="", justify="left")
        self.rules_fixed.grid(row=row, column=0, columnspan=4, sticky="w")
        self.show_fixed_rules()

    def show_fixed_rules(self):
        if not getattr(self, "rules_fixed", None) or not self.p.sizable:
            return
        self.rules_fixed.config(text=(
            f"Bankroll {self.bank_var.get()} · Stop-loss {self.stop_var.get()} · Position stop "
            f"{self.pstop_var.get()} · Max markets {self.markets_var.get()} · Hedge after "
            f"{self.hedge_var.get()} · Back off {self.back_var.get()}"))

    def read_rule_vars(self):
        out = {}
        for name, (on, val, kind) in self.rule_vars.items():
            rec = {"on": bool(on.get())}
            if kind == "terms":
                rec["value"] = val.get("1.0", "end").strip()
            elif kind != "flag":
                rec["value"] = val.get().strip()
            out[name] = rec
        return out

    def save_rules(self):
        rules = load_rules(self.p.dir)
        for k, v in self.read_rule_vars().items():
            rules[k].update(v)
        err = check_rules(rules)
        if err:
            self.rules_lbl.config(text=err, foreground=self.RED)
            return
        try:
            os.makedirs(self.p.dir, exist_ok=True)
            with open(rules_path(self.p.dir), "w", encoding="utf-8") as f:
                json.dump(rules, f, indent=1)
        except OSError as e:
            self.rules_lbl.config(text=f"Could not save: {e}", foreground=self.RED)
            return
        running = self.mode in ("running", "paused", "starting", "stale", "external")
        if running and self.p.sizable:
            err = send_live_rules(self.p.state_dir, rules)
            if err:
                self.rules_lbl.config(text=f"Saved, but not sent to the running bot: {err}",
                                      foreground=self.RED)
                return
        self.rules_lbl.config(foreground=self.GREEN, text="Saved." + (
            " The running bot uses the new rules right away (no Stop / Start needed)." if running
            else " They apply when you press Start."))

    def reset_rules(self):
        if not messagebox.askyesno("Reset the rules?", "Put every rule back to its default value?"):
            return
        d = rule_defaults()
        for name, (on, val, kind) in self.rule_vars.items():
            on.set(bool(d[name]["on"]))
            if kind == "terms":
                val.delete("1.0", "end")
                val.insert("1.0", d[name]["value"])
            elif kind != "flag":
                val.set(f"{float(d[name]['value']):g}")
        self.save_rules()

    def widths_path(self):
        return os.path.join(self.p.dir, "column_widths.json")

    def make_tree(self, name, parent, cols, right, stretch):
        """A table whose columns can be dragged to any width (down to 30 px; a horizontal
        scrollbar shows when they don't fit). Widths are remembered per table in
        column_widths.json. Only the last listed stretch column fills spare room."""
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings")
        saved = read_json(self.widths_path()).get(name) or {}
        fill = [k for k in stretch][-1:]
        for key, title, width in cols:
            tree.heading(key, text=title)
            w = saved.get(key)
            tree.column(key, width=int(w) if isinstance(w, (int, float)) and w >= 30 else width,
                        minwidth=30, anchor="e" if key in right else "w",
                        stretch=(key in fill and not saved))
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=sb.set, xscrollcommand=hb.set)
        hb.pack(side="bottom", fill="x")
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def remember(_e=None):
            data = read_json(self.widths_path())
            data[name] = {k: tree.column(k, "width") for k in tree["columns"]}
            try:
                os.makedirs(self.p.dir, exist_ok=True)
                with open(self.widths_path(), "w", encoding="utf-8") as f:
                    json.dump(data, f)
            except OSError:
                pass
            for k in tree["columns"]:             # the user sizes them now: no auto-fill
                tree.column(k, stretch=False)

        def release(e):
            if tree.identify_region(e.x, e.y) in ("separator", "heading") and \
                    any(tree.column(k, "width") != w for k, w in widths.items()):
                remember()
            widths.update({k: tree.column(k, "width") for k in tree["columns"]})

        widths = {}
        tree.bind("<ButtonPress-1>", lambda e: widths.update(
            {k: tree.column(k, "width") for k in tree["columns"]}), add="+")
        tree.bind("<ButtonRelease-1>", release, add="+")

        # Drag a heading to move its column, click it to sort (column_widths.json)
        enable_columns(tree, name, self.widths_path())
        if "market" in [c[0] for c in cols]:
            self.link_market_column(tree)
        return tree

    def link_market_column(self, tree):
        """A click on a market's name opens its page on Polymarket (hand cursor over the names)."""
        def slug_at(event):
            shown = list(tree["displaycolumns"])
            shown = list(tree["columns"]) if shown in (["#all"], []) else shown
            col = "#" + str(shown.index("market") + 1) if "market" in shown else None
            if tree.identify_region(event.x, event.y) != "cell" or tree.identify_column(event.x) != col:
                return None
            return slug_of_iid(tree.identify_row(event.y))

        def click(event):
            slug = slug_at(event)
            if slug:
                import webbrowser
                webbrowser.open(market_url(slug))

        def hover(event):
            tree.configure(cursor="hand2" if slug_at(event) else "")

        def menu(event):
            slug = slug_at(event)
            if not slug:
                return
            m = tk.Menu(tree, tearoff=0)
            m.add_command(label="Open on Polymarket", command=lambda: __import__("webbrowser").open(market_url(slug)))
            m.add_command(label="Copy link", command=lambda: copy(market_url(slug)))
            try:
                m.tk_popup(event.x_root, event.y_root)
            finally:
                m.grab_release()

        def copy(text):
            tree.clipboard_clear()
            tree.clipboard_append(text)

        def copy_selected(_event=None):
            slugs = [slug_of_iid(i) for i in tree.selection()]
            links = [market_url(sl) for sl in slugs if sl]
            if links:
                copy("\n".join(links))

        tree.bind("<Button-1>", click, add="+")
        tree.bind("<Motion>", hover, add="+")
        tree.bind("<Button-3>", menu, add="+")
        tree.bind("<Button-2>", menu, add="+")          # macOS right click
        tree.bind("<Control-c>", copy_selected, add="+")
        tree.heading("market", text=tree.heading("market", "text") + "  (click to open, right-click to copy link)")

    # ---- state ---------------------------------------------------------------
    def in_docker(self):
        return docker_runner.wanted(read_env(), self.p.key)

    def managed_alive(self):
        st = self.status
        if st.get("docker"):
            return st.get("state") in LIVE_STATES and self.dock.alive(st)
        return st.get("state") in LIVE_STATES and pid_alive(st.get("pid"))

    def compute_mode(self):
        self.status = read_json(self.p.status_file)
        if self.setting_up:
            return "setup"
        if self.managed_alive():
            if self.stop_requested_at:
                return "stopping"
            age = time.time() - float(self.status.get("updated", 0))
            if age > max(90.0, 3 * float(self.status.get("loop_s") or 20)):
                return "stale"
            return self.status["state"]
        if self.external:
            return "stopping" if self.stop_requested_at else "external"
        self.stop_requested_at = None
        if read_json(self.p.state_file).get("stopped"):
            return "stop_loss"
        return "crashed" if self.status.get("state") == "crashed" else "stopped"

    def refresh_external(self, force=False):
        """Look for bots started outside the panel (slow, so threaded)."""
        if self.external_busy or (not force and time.time() - self.external_checked < 10):
            return
        self.external_busy = True

        def work():
            procs = find_bot_processes()
            own = self.status.get("pid") if self.managed_alive() else None
            result = [(p, c) for p, c in procs if p != own and self.p.owns(c)]
            self.root.after(0, lambda: self._set_external(result))

        threading.Thread(target=work, daemon=True).start()

    def _set_external(self, procs):
        self.external = procs
        self.external_checked = time.time()
        self.external_busy = False

    # ---- periodic refresh ----------------------------------------------------
    def tick(self):
        try:
            self.mode = self.compute_mode()
            if self.mode in ("stopped", "crashed", "external", "stop_loss", "stopping"):
                self.refresh_external()
            self.load_events()
            self.run_kill_if_due()
            self.render()
        except Exception as e:                    # keep the window alive no matter what
            self.detail_lbl.config(text=f"(display error: {e!r})")
        self.root.after(1000, self.tick)

    def bot_mode_name(self):
        m = self.status.get("mode") if self.managed_alive() else None
        if not m and self.feed.last_start:
            m = self.feed.last_start.get("mode")
        return MODE_NAMES.get(m, "")

    def render(self):
        st, mode = self.status, self.mode
        mname = self.bot_mode_name()
        tag = f" ({mname})" if mname else ""
        if st.get("docker"):
            tag += " via Docker + Mullvad"
        live_q = [m for m in self.feed.markets.values()
                  if m["status"] and m["status"][0] == "quoting" and time.time() - m["status"][2] < 300]
        nselling = sum(1 for m in live_q if selling_only(m.get("quote")))
        nquoting = len(live_q) - nselling
        selling_txt = f", selling {nselling} held" if nselling else ""
        titles = {
            "running": f"●  RUNNING{tag} - quoting {nquoting} market{'s' * (nquoting != 1)}{selling_txt}",
            "paused": f"❚❚  PAUSED{tag} - orders pulled, positions still watched",
            "starting": f"●  STARTING{tag} - loading markets...",
            "setup": ("●  STARTING IN DOCKER - VPN and container..." if self.in_docker()
                      else "●  SETTING UP - installing packages..."),
            "stopping": "■  STOPPING...",
            "stopped": "■  STOPPED",
            "crashed": "✖  STOPPED WITH AN ERROR",
            "external": f"●  RUNNING{tag} (started outside the panel)",
            "stale": "?  NOT RESPONDING",
            "stop_loss": "✖  STOPPED BY THE STOP-LOSS",
            "stop_exit": "✖  STOP-LOSS: no new buys, selling the shares held",
        }
        self.state_lbl.config(text=titles[mode], fg=self.COLORS[mode])
        self.app.show_tab_state(self, mode)

        last_act = self.feed.last_epoch or mtime(self.p.events)
        if mode in ("running", "paused", "stopping", "stale") and st.get("started"):
            up = time.time() - float(st.get("started", time.time()))
            parts = [f"Running for {human_duration(up)}", f"{st.get('cycles', 0):,} cycles",
                     f"{st.get('markets', 0)} markets loaded",
                     f"every {st.get('loop_s', 20):g}s"]
            dur = st.get("duration") or 0
            if dur:
                parts.append(f"stops by itself in {human_duration(dur - up)}")
            if st.get("error"):
                parts.append(f"last error: {st['error'][:80]}")
            if mode == "stale":
                parts.append(f"no update for {human_duration(time.time() - st['updated'])}"
                             " (was the PC asleep?)")
            mine = getattr(self.app, "version", "")
            if mine and st.get("version", "") != mine:
                parts.insert(0, f"⚠ this bot still runs v{st.get('version') or 'older'} (panel is "
                                f"v{mine}): press Stop, then Start, to use the new version")
            detail = "   ·   ".join(parts)
        elif mode == "starting":
            detail = "Fetching the reward markets from Polymarket..."
        elif mode == "setup":
            detail = ("First start in this folder: creating .venv and installing the bot's packages. "
                      "This takes a minute or two; the bot starts by itself afterwards.")
        elif mode == "external":
            pids = ", ".join(str(p) for p, _ in self.external)
            act = f"last activity {human_duration(time.time() - last_act)} ago" if last_act \
                else "no activity logged yet"
            detail = (f"A bot started outside this panel is running (PID {pids}), {act}. "
                      "The numbers below are live; Stop will end it.")
        elif mode == "stop_loss":
            s = read_json(self.p.state_file)
            detail = (f"Stopped at {localize_text(str(s.get('stopped_at', '?')))} with equity "
                      f"{money(s.get('stop_equity'))} (start {money(s.get('start_equity'))}). "
                      "Press Start to trade again in this session (the limit then counts from the "
                      "P&L at that moment), or Reset session… to start a new one.")
        elif mode == "stop_exit":
            s = read_json(self.p.state_file)
            detail = (f"The stop-loss fired at {localize_text(str(s.get('stopped_at', '?')))}: no new buys. "
                      "Shares held are still sold (exit sell, hedge, big-drop hold); the bot stops once "
                      "none are left. Press Start to trade again now.")
        elif mode == "crashed":
            detail = f"Error: {st.get('error', '?')}  (see Open log). Press Start to try again."
        else:
            detail = f"Press Start to begin. Settings: {self.p.summary()}."
            if self.p.sizable and self.choice_error():
                detail = self.choice_error()
        if mode in ("running", "paused", "stale", "external") and self.p.sizable and self.choice_error():
            detail = "Not sent to the bot: " + self.choice_error()
        if self.kill_pending or self.kill_file_at:
            detail = "KILL SWITCH: cancelling every order and selling every position at market…"
        self.detail_lbl.config(text=detail)
        if self.records:
            t, what, mkt, det = describe(self.records[-1])
            line = f"Last event: {t}  {what}  {mkt}  {det}"
        else:
            last = tail_lines(self.p.log)
            line = "Last log line: " + (last[0] if last else "")
        self.log_lbl.config(text=line[:220])

        live = mode in ("running", "paused", "starting", "stale", "stop_exit")
        idle = mode in ("stopped", "crashed")
        self.start_btn.state(["!disabled"] if idle or mode in ("stop_loss", "stop_exit") else ["disabled"])
        # Run for / Bankroll / Stop-loss / Position stop can be changed while the bot runs: the
        # change reaches it within a second (see push_settings). Only the mode needs a restart.
        editable = idle or mode in ("running", "paused", "stale", "external")
        if self.mode_box is not None:
            self.mode_box.state(["!disabled", "readonly"] if idle else ["disabled"])
        self.duration_box.state(["!disabled", "readonly"] if editable else ["disabled"])
        for box in (self.bank_box, self.stop_box, self.pstop_box, self.markets_box,
                    self.hedge_box, self.back_box):   # typed into
            if box is not None:
                box.state(["!disabled", "!readonly"] if editable else ["disabled"])
        self.pause_btn.config(text="▶  Resume" if mode == "paused" else "❚❚  Pause")
        self.pause_btn.state(["!disabled"] if mode in ("running", "paused") else ["disabled"])
        self.stop_btn.state(["!disabled"] if (live or mode == "external") else ["disabled"])
        self.can_reset = mode in ("stopped", "crashed", "stop_loss")
        if self.app.current_panel() is self:
            self.app.sync_tab_buttons()

        self.render_cards()
        self.render_markets()
        self.render_scanner()
        self.render_orders()
        self.render_history()
        for t in (self.mk_tree, self.fill_tree, self.ord_tree, self.scan_tree, self.hist_tree, self.ev_tree):
            apply_sort(t)

        # a polite stop that is taking too long -> offer to force it
        if mode == "stopping" and self.stop_requested_at \
                and time.time() - self.stop_requested_at > 30:
            self.stop_requested_at = time.time()
            pids = [int(st.get("pid", 0))] if self.managed_alive() else \
                [p for p, _ in self.external]
            if messagebox.askyesno("Bot not stopping",
                                   "The bot has not stopped after 30 seconds.\n\n"
                                   "Force it to stop now? (Orders are not cancelled by a force-"
                                   "stop; they expire by themselves within about 6 minutes.)"):
                for pid in pids:
                    force_kill(pid)
                self.refresh_external(force=True)

    def render_cards(self):
        self.show_fixed_rules()
        eq_line = tail_lines(self.p.equity)
        cash = equity = pnl = None
        if eq_line and not eq_line[0].startswith("ts"):
            try:
                _, cash, equity, pnl = eq_line[0].split(",")[:4]
                cash, equity, pnl = float(cash), float(equity), float(pnl)
            except ValueError:
                cash = equity = pnl = None
        max_loss = self.p.setting("MAX_LOSS", 10.0)
        chosen_stop = str(self.p.chosen.get("STOP_LOSS", "")).strip()
        if self.p.chosen.get("BANKROLL") == "all" and chosen_stop and not chosen_stop.endswith("%"):
            try:                                    # whole balance with a fixed $ stop-loss
                max_loss = stop_loss_usd(chosen_stop, 0)
            except ValueError:
                pass
        if self.managed_alive() and isinstance(self.status.get("max_loss"), (int, float)) \
                and self.status["max_loss"] > 0:
            max_loss = float(self.status["max_loss"])     # what the running bot actually uses

        def show(key, value, sub="", signed=True, color=None):
            val, sublbl = self.cards[key]
            if color is None and signed and isinstance(value, (int, float)):
                color = self.GREEN if value > 0.004 else self.RED if value < -0.004 else "black"
            val.config(text=money(value, signed) if not isinstance(value, str) else value,
                       fg=color or "black")
            sublbl.config(text=sub)

        dep = self.status.get("deposits") if self.managed_alive() else None
        show("equity", equity, ("" if cash is not None else "no data yet")      # v1.59: no "cash $X"
             + (f"{money(dep, True)} deposited" if isinstance(dep, (int, float)) and abs(dep) >= 0.01 else ""),
             signed=False)
        # Trading P&L, rewards and total count from the start of this session (the last Reset
        # session); every session's totals stay in the Results tab. Trades come from the
        # wallet's record: those closed this session plus the shares held now.
        h = self.hist if self.hist is not None and not self.hist["error"] else None
        start = self.hist.get("start") if self.hist is not None else None
        trading = None
        if h is not None:
            trading = hist_trading(h, self.feed.markets, since=start if start is not None else float("inf"))
        if trading is not None:
            show("trading", trading, "this session: trades closed + shares held now")
        elif self.hist is None:
            show("trading", "-", "loading from Polymarket…", signed=False, color=self.GREY)
        else:                                   # no wallet record: this session's equity
            show("trading", pnl, "this session (positions at mid); wallet record not available")
            trading = pnl
        paid_days = dict(self.hist.get("session_paid") or {}) if self.hist is not None else {}
        paid = sum(paid_days.values()) if self.hist is not None else None
        est = sum(self.reward_factor() * (m["quote"] or {}).get("est_reward_day", 0)
                  for m in self.feed.markets.values()
                  if (m["status"] or ("",))[0] == "quoting" and m["quote"])
        hours = self.clock.secs / 3600
        per_h = f"{money(paid / hours)}/h earned" if paid is not None and hours >= 0.1 else "-/h earned"
        show("rewards", paid if paid is not None else ("-" if self.hist is not None else "…"),
             f"this session · {per_h} · est. {money(est)}/day now", signed=False,
             color=self.GREEN if paid else self.GREY)
        got = self.hist.get("received") if self.hist is not None else None   # payouts (stop-loss)
        total = trading + (paid or 0) if isinstance(trading, (int, float)) else None
        if total is not None:
            show("total", total, "trading + rewards, this session")
        else:
            show("total", "-", "loading…", signed=False, color=self.GREY)
        value, opnl, n, unknown = open_card(self.open_positions(), self.hist, self.managed_alive())
        if n and unknown == n:
            show("open", "?", f"{n} position{'s' * (n != 1)} worth {money(value)} at mid; buy price "
                 "not known yet", signed=False, color=self.GREY)
        elif n:
            show("open", opnl, f"{n} position{'s' * (n != 1)} worth {money(value)} at mid, vs buy price"
                 + (f" ({unknown} without a buy price)" if unknown else ""))
        else:
            show("open", "-", "no shares held", signed=False, color=self.GREY)
        self.render_rate(total, pnl, equity)
        if pnl is not None:
            # Reward payouts sent to the wallet this session raise equity but give no stop-loss
            # room: the bot takes them out too (v1.40).
            payouts = sum(u for ts, u in (got or []) if start is not None and ts >= start)
            floor = read_json(self.p.state_file).get("stop_floor") or 0.0   # after Start past a stop
            try:
                floor = float(floor)
            except (TypeError, ValueError):
                floor = 0.0
            room = max(0.0, max_loss + pnl - payouts - floor)
            pct = 100 * room / max_loss if max_loss else 0
            color = self.GREEN if pct > 50 else "#d97706" if pct > 20 else self.RED
            show("stop", f"${room:,.2f}", "",
                 signed=False, color=color)
            self.stop_bar["value"] = pct
        else:
            show("stop", "-", "", signed=False, color=self.GREY)
            self.stop_bar["value"] = 100

    def open_positions(self):
        """(value at mid, P&L vs buy price, positions) over the markets in the last quotes."""
        value = pnl = 0.0
        n = unknown = 0
        for m in self.feed.markets.values():
            q = m.get("quote") or {}
            if (m.get("status") or ("",))[0] == "dropped":
                continue
            v, p_, k, u = open_pnl(q, self.feed.buys.get(q.get("market")))
            value, pnl, n, unknown = value + v, pnl + p_, n + k, unknown + u
        return value, pnl, n, unknown

    def render_rate(self, total, pnl, equity):
        """Beside the buttons: this session's run time and ROI per day / per month. Profit =
        trading P&L + rewards paid this session, on the money the session started with, scaled
        from its run time; the month is a straight 30-day projection, so only an estimate.
        Every session's numbers stay in the Results tab."""
        self.clock.update()
        live = self.mode in ("running", "paused", "stale", "stopping", "external")
        secs = self.clock.secs
        if secs > 0:
            self.rt_val.config(text=human_duration(secs), fg=self.GREEN if live else "black")
            since = f"since {fmt_time(self.clock.first, '%d %b %H:%M')}" if self.clock.first else "this session"
            self.rt_sub.config(text=since + (" · running" if live else ""))
        else:
            self.rt_val.config(text="-", fg=self.GREY)
            self.rt_sub.config(text="starts with the first cycle")
        rate = roi_rates(total, equity, pnl, secs, self.p.setting("BANKROLL", 100))
        if rate is None:
            for lbl in (self.roi_day, self.roi_month):
                lbl.config(text="-", fg=self.GREY)
            self.roi_sub.config(text="after a few minutes of running")
            return
        day, month, base, profit = rate
        color = self.GREEN if day > 0.00005 else self.RED if day < -0.00005 else "black"
        self.roi_day.config(text=f"{day:+.2%}", fg=color)
        self.roi_month.config(text=f"{month:+.1%}", fg=color)
        self.roi_sub.config(text=f"{money(profit, True)} P&L + rewards on {money(base)}")

    def render_history(self):
        """Trade history tab: loaded in the background when the panel opens, then every
        HIST_EVERY_S (and a few seconds after a fill or sale) from Polymarket's record of the
        wallet, so closes made while the bot is off show too."""
        if not self.hist_busy and time.time() - self.hist_at > HIST_EVERY_S:
            self.hist_busy, self.hist_at = True, time.time()

            def work():
                try:
                    self.hist_new = build_history(self.p)
                finally:
                    self.hist_busy = False
            threading.Thread(target=work, daemon=True).start()
        if self.hist_new is None:
            return
        self.hist, self.hist_new = self.hist_new, None
        h = self.hist
        tree = self.hist_tree
        tree.delete(*tree.get_children())
        mids = {slug: (m.get("quote") or {}).get("mid") for slug, m in self.feed.markets.items()}
        k = self.reward_factor()
        i = 0
        unreal = value = 0.0
        for r in h["open"]:                            # open positions are in the Fills tab
            px = r.get("now_price")
            if px is None and isinstance(mids.get(r["slug"]), (int, float)):
                px = mids[r["slug"]] if r["token"] == "YES" else 1 - mids[r["slug"]]
            if px is not None:
                unreal += r["size"] * (px - r["buy"])
                value += r["size"] * px
        total = wins = 0
        cost = 0.0
        for r in h["closed"]:
            total += r["pnl"]
            cost += r["size"] * r["buy"]
            wins += r["pnl"] > 0.004
            tree.insert("", "end", iid=f"h{i}|{r['slug']}",
                        tags=("win" if r["pnl"] > 0.004 else "loss" if r["pnl"] < -0.004 else "",),
                        values=(fmt_time(r["closed"], "%d %b %H:%M"), pretty_market(r["slug"]), r["token"],
                                f"{r['size']:g}", f"{r['buy']:g}", r["how"], f"{r['sell']:g}",
                                human_duration((r["closed"] or 0) - (r["opened"] or 0)),
                                money(r["pnl"], True),
                                money(k * r["est_rewards"]) if isinstance(r.get("est_rewards"), (int, float))
                                else "-"))
            i += 1
        n = len(h["closed"])
        rew = k * sum(r.get("est_rewards") or 0 for r in h["closed"])
        txt = (f"{n} closed trade{'s' * (n != 1)}: {wins} won, {n - wins} lost or flat, total cost "
               f"{money(cost)}, total {money(total, True)}"
               + (f" ({total / cost:+.1%} of cost)" if cost > 0 else "")
               + f" (est. rewards while quoting them {money(rew)})")
        if h["open"]:
            txt += (f"  ·  {len(h['open'])} open, worth {money(value)} ({money(unreal, True)} so far; "
                    f"see the Fills tab)")
        txt += f"  ·  {h['source']}, updated {fmt_time(h['at'], '%H:%M')}" if h["source"] else ""
        if h["error"]:
            txt = h["error"] + (f"  (last loaded {fmt_time(h['at'], '%H:%M')})" if n else "")
        self.hist_lbl.config(text=txt)
        self.hist_empty.config(text=h["error"] or "No closed trades yet.")
        self.place_empty(tree, self.hist_empty)
        self.render_fills()                            # drops fills closed since

    def render_orders(self):
        path = os.path.join(self.p.state_dir, "open_orders.json")
        mt = mtime(path)
        if mt == self.ord_mtime and mt is not None and time.time() - mt < 120:
            return
        self.ord_mtime = mt
        data = read_json(path)
        rows, head = orders_table(data)
        self.ord_lbl.config(text=head)
        tree = self.ord_tree
        keep = tree.selection()
        tree.delete(*tree.get_children())
        self.ord_recs = {}
        for (tag, values), o in zip(rows, order_recs(data)):
            iid = f"{o.get('id')}|{o.get('market', '')}"
            if iid in self.ord_recs:
                continue
            self.ord_recs[iid] = o
            tree.insert("", "end", iid=iid, values=values, tags=(tag,) + (("manual",) if o.get("manual") else ()))
        keep = [i for i in keep if tree.exists(i)]
        if keep:
            tree.selection_set(keep)
        self.place_empty(tree, self.ord_empty)
        self.sync_order_buttons()

    def render_scanner(self):
        path = os.path.join(self.p.state_dir, "scanner.json")
        mt = mtime(path)
        if mt == self.scan_mtime:
            return
        self.scan_mtime = mt
        data = read_json(path)
        self.scan_pools = {r.get("slug"): r.get("pool_day") for r in (data.get("candidates") or [])}
        self.scan_vols = {r.get("slug"): r.get("volume_24h") for r in (data.get("candidates") or [])}
        late = max(0.0, (time.time() - (data.get("scanned_at") or time.time())) / 3600)
        self.scan_ages = {r.get("slug"): r["age_h"] + late for r in (data.get("candidates") or [])
                          if isinstance(r.get("age_h"), (int, float))}
        tree = self.scan_tree
        tree.delete(*tree.get_children())
        if not data:
            self.scan_lbl.config(text="The bot picks its markets with a scan when it starts and then "
                                      "every 20 minutes (AUTO_MARKETS=true).")
            self.place_empty(tree, self.scan_empty)
            return
        picks = data.get("picks") or []
        nxt = data.get("next_scan")
        self.scan_lbl.config(text=(
            f"Last scan {fmt_time(data.get('scanned_at'), '%H:%M')} ({data.get('took_s', '?')}s): "
            f"{data.get('markets_seen', 0):,} rewarded markets, {data.get('books_read', 0)} "
            f"books read, {len(picks)} picked within ${data.get('budget', 0):g}."
            + (f"  Next scan ~{fmt_time(nxt, '%H:%M')}." if nxt else "")
            + "  Estimates are optimistic."
            + ("  Ranked by score = 0.8 x est. $/day - expected fill loss." if any(
                isinstance(r.get("score_day"), (int, float)) for r in data.get("candidates") or []) else "")
            + (f"\nOrange: good pools left out because their minimum order costs more than the "
               f"${data.get('per_market', 0):g} each market gets (their $/day is what a minimum "
               "order would earn). When fewer than the maximum number of markets pass, one whose minimum "
               "fits 40% of the bank can fill an empty slot." if data.get("too_big") else "")))
        for r in (data.get("candidates") or []) + (data.get("too_big") or []):
            picked = bool(r.get("picked"))
            name = pretty_market(r.get("slug")) + (f"  ({r['skip']})" if r.get("skip") else "")
            if r.get("slot_fill"):
                name += f"  (fills an empty slot: minimum ${r.get('min_cost', 0):.2f})"
            tree.insert("", "end", iid=f"s{len(tree.get_children())}|{r.get('slug', '')}", values=(
                "✓" if picked else "", name, money(r["est_day"]) if isinstance(r.get("est_day"), (int, float)) else "-",
                money(r["exp_loss_day"]) if isinstance(r.get("exp_loss_day"), (int, float)) else "-",
                money(r["score_day"]) if isinstance(r.get("score_day"), (int, float)) else "-",
                (f"{r['sells_day']:g}" + (f" ({r['sells_hours']:g}h)" if isinstance(r.get("sells_hours"), (int, float))
                                           else "")) if isinstance(r.get("sells_day"), (int, float)) else "-",
                money(r.get("cost")), f"{r.get('share', 0):.1%}", money(r.get("pool_day")),
                f"{r.get('min_size', 0):g}",
                money(r["min_cost"]) if isinstance(r.get("min_cost"), (int, float)) else "-",
                f"{r.get('mid', 0):.3f}",
                f"${r['volume_24h']:,.0f}" if isinstance(r.get("volume_24h"), (int, float)) else "-",
                f"${r['depth']:,.0f}" if isinstance(r.get("depth"), (int, float)) else "-",
                sides_text(r.get("sides_txt"), r.get("sides_why")),
                age_text(r.get("age_h")),
                f"{r['swing'] * 100:.0f}c" if isinstance(r.get("swing"), (int, float)) else "-",
                r.get("end", "")),
                tags=("picked",) if picked else ("toobig",) if r.get("too_big") else ())
        self.place_empty(tree, self.scan_empty)

    def reward_factor(self):
        c = (self.hist or {}).get("calib") if self.hist is not None else None
        return c[0] if c else REWARD_FACTOR

    def render_markets(self):
        tree = self.mk_tree
        k = self.reward_factor()
        # pool $/day from the last scan, for quotes logged before the bot wrote it itself
        pools = getattr(self, "scan_pools", {})
        vols = getattr(self, "scan_vols", {})          # 24 h volume, from the last scan
        ages = getattr(self, "scan_ages", {})          # market age in hours, from the last scan
        now = time.time()
        want = []
        sums = []
        for slug, m in self.feed.markets.items():
            q = m["quote"] or {}
            kind, why, ep = m["status"] or ("?", "", m["seen"])
            if kind == "dropped":
                continue                      # no longer picked by the scanner and nothing held
            label = {"quoting": "Quoting", "skipped": "Skipped: ", "pulled": "Pulled: "}.get(
                kind, kind) + (localize_text(why) if kind != "quoting" else "")
            tag = kind
            if self.mode in ("stopped", "crashed", "stop_loss"):
                tag = "old"
            elif self.mode == "stop_exit" and kind == "quoting":
                label = "Stop-loss: selling held shares, no buys"
            elif self.mode == "paused" and kind == "quoting":
                label, tag = "Paused (orders pulled)", "pulled"
            elif kind == "quoting" and now - ep > 300:
                label, tag = f"No quote for {human_duration(now - ep)}", "old"
            elif kind == "quoting" and selling_only(q):
                label = "Selling held shares, no buys"
            quotes = q.get("quotes") or []
            if "on_book" in q and kind == "quoting":      # live: the orders Polymarket really has
                quotes = q["on_book"]
                if not quotes and q.get("quotes") and tag == "quoting":
                    label, tag = "Not on the book (see Event log)", "pulled"
            row = (pretty_market(slug), label,
                   f"{q['mid']:.3f}" if isinstance(q.get("mid"), (int, float)) else "-",
                   f"{q.get('pos_yes', 0):g}" if q else "-",
                   f"{q.get('pos_no', 0):g}" if q else "-",
                   ",  ".join(quotes) if (quotes and kind == "quoting") else
                   ("none" if "on_book" in q and kind == "quoting" else "-"),
                   sides_text(q.get("sides"), q.get("sides_why")) if kind == "quoting" else "-",
                   money(orders_cost(quotes)) if (quotes and kind == "quoting") else "-",
                   f"{q['min_size']:g}" if isinstance(q.get("min_size"), (int, float)) else "-",
                   f"{q['est_share']:.1%}" if isinstance(q.get("est_share"), (int, float))
                   and kind == "quoting" else "-",
                   money(k * q["est_reward_day"]) if kind == "quoting"
                   and isinstance(q.get("est_reward_day"), (int, float)) else "-",
                   day_roi_text(k * q["est_reward_day"] if isinstance(q.get("est_reward_day"), (int, float))
                                else None, orders_cost(quotes))
                   if (quotes and kind == "quoting") else "-",
                   pool_text(q.get("pool_day", pools.get(slug))),
                   f"${vols[slug]:,.0f}" if isinstance(vols.get(slug), (int, float)) else "-",
                   f"${q['book_depth']:,.0f}" if isinstance(q.get("book_depth"), (int, float)) else "-",
                   f"${q['exit_depth']:,.0f}" if isinstance(q.get("exit_depth"), (int, float)) else "-",
                   f"${q['exit_depth_1c']:,.0f}" if isinstance(q.get("exit_depth_1c"), (int, float))
                   else "-",
                   age_text(ages.get(slug)))
            want.append((slug, row, tag))
            if quotes and kind == "quoting":
                sums.append((orders_cost(quotes), k * q["est_reward_day"]
                             if isinstance(q.get("est_reward_day"), (int, float)) else None))
        want.sort(key=lambda x: (x[2] != "quoting", x[0]))
        if sums:
            cost, est, roi = markets_totals(sums)
            blank = ["" for _ in row]
            cols = list(tree["columns"])
            blank[cols.index("market")] = f"Total: {len(sums)} market{'s' * (len(sums) != 1)} quoting"
            blank[cols.index("cost")] = money(cost)
            blank[cols.index("day")] = money(est)
            blank[cols.index("roi")] = f"{roi:.0%}" if roi is not None else "-"
            want.append(("__total__", tuple(blank), "total"))
        existing = set(tree.get_children())
        for i, (slug, row, tag) in enumerate(want):
            iid = "m:" + slug
            if iid in existing:
                tree.item(iid, values=row, tags=(tag,))
                tree.move(iid, "", i)
                existing.discard(iid)
            else:
                tree.insert("", i, iid=iid, values=row, tags=(tag,))
        if existing:
            tree.delete(*existing)
        self.place_empty(tree, self.mk_empty)

    # ---- events / fills ------------------------------------------------------
    def load_events(self):
        if self.feed.offset and not os.path.exists(self.p.events):
            self.feed.reset()
        before = self.feed.offset
        recs = self.feed.read_new()
        if self.feed.offset < before or (before == 0 and self.records):   # reset/new test
            self.records.clear()
            self.ev_tree.delete(*self.ev_tree.get_children())
            self.fill_tree.delete(*self.fill_tree.get_children())
            self.fills_shown = 0
            self.fill_recs = {}
        self.records.extend(recs)
        for rec in recs:
            self.add_event_row(rec)
        if before and any(r.get("event") in TRADE_EVENTS for r in recs):
            # a fill or a sale: reload the history (and the cards) in ~5 s, once Polymarket's
            # record has it, instead of waiting for the next 15 s reload
            self.hist_at = min(self.hist_at, time.time() - HIST_EVERY_S + 5)
        kids = self.ev_tree.get_children()
        if len(kids) > MAX_ROWS:
            self.ev_tree.delete(*kids[MAX_ROWS:])
        if len(self.feed.fills) != self.fills_shown:
            self.fills_shown = len(self.feed.fills)
            self.render_fills()

    def render_fills(self):
        """Fills tab: every position the wallet holds now (Polymarket's record; the bot's own fill
        log while that is loading), with its numbers and what the bot will do with it."""
        h = self.hist if self.hist is not None and not self.hist["error"] else None
        rows = open_position_rows(self.feed.fills, h["open"] if h else None)
        tree = self.fill_tree
        hold = self.no_hedge_keys()
        st = read_json(os.path.join(self.p.state_dir, "state.json"))
        drops = {f"{x.get('market')}|{x.get('token')}": x for x in ((st.get("holds") or {}).values()
                                                                  if isinstance(st, dict) else [])}
        n, saved = holds_summary(os.path.join(self.p.state_dir, "holds.csv"))
        self.holds_lbl.config(text=f"Big-drop holds: {n} closed, {money(saved, True)} vs selling at market"
                              if n else ("Big-drop holds: none closed yet" if drops else ""))
        selected = {position_key(self.fill_recs[i]) for i in tree.selection() if i in self.fill_recs}
        tree.delete(*tree.get_children())
        self.fill_recs = {}
        k = self.reward_factor()
        alive = self.mode in ("running", "paused", "stale", "external", "stop_exit", "starting")
        hedge_s = float(self.status.get("hedge_after_s") or 180)
        hold_s = float(self.status.get("hold_max_s") or 6 * 3600)
        now_t = time.time()
        for i, r in enumerate(rows):
            slug, tok, size, buy = r["slug"], r["token"], r["size"], r.get("buy")
            px = r.get("now")
            if px is None:
                mid = ((self.feed.markets.get(slug) or {}).get("quote") or {}).get("mid")
                if isinstance(mid, (int, float)):
                    px = mid if tok == "YES" else round(1 - mid, 4)
            cost = buy * size if isinstance(buy, (int, float)) else None
            value = px * size if px is not None else None
            pnl = value - cost if value is not None and cost is not None else None
            f = {"market": slug, "token": tok, "size": size, "price": buy, "_epoch": r.get("t")}
            key = position_key(f)
            big = drops.get(key)
            if key in hold:
                auto = "off: held by hand (Don't hedge)"
            elif not alive:
                auto = "bot not running: no automatic sells"
            elif big:
                end = (r.get("t") or big.get("t") or now_t) + hold_s     # the bot's timer starts at the buy
                auto = (f"big-drop hold until {fmt_time(end, '%H:%M')} (market paid {big.get('bid_at_hold')} "
                        f"then); the exit sell stays")
            else:
                due = (r.get("t") or now_t) + hedge_s
                left = due - now_t
                auto = (f"hedge at market in {human_duration(left)} unless the exit sell fills" if left > 0
                        else "hedge due: market sell (or big-drop hold if 20%+ under)")
                if size < 5:
                    auto = "under 5 shares: sold at the bid once it reaches entry + 1c; " + auto
            iid = f"f{i}|{slug}"
            self.fill_recs[iid] = f
            tags = ("held",) if key in hold or big else \
                ("win",) if pnl is not None and pnl > 0.004 else ("loss",) if pnl is not None and pnl < -0.004 \
                else ("BUY",)
            tree.insert("", "end", iid=iid, tags=tags, values=(
                fmt_time(r.get("t"), "%d %b %H:%M:%S"), pretty_market(slug), tok, f"{size:g}",
                f"{buy:g}" if isinstance(buy, (int, float)) else "?",
                f"{px:g}" if px is not None else "-", money(cost), money(value),
                money(pnl, True) if pnl is not None else "-",
                f"{pnl / cost:+.1%}" if pnl is not None and cost else "-",
                money(k * r["est_rewards"]) if isinstance(r.get("est_rewards"), (int, float)) else "-",
                human_duration(now_t - r["t"]) if r.get("t") else "-",
                exit_order_text(((self.feed.markets.get(slug) or {}).get("quote") or {}), tok)
                if alive else "-",
                auto))
            if key in selected:
                tree.selection_add(iid)
        self.place_empty(tree, self.fill_empty)
        self.sync_fill_buttons()
        self.nb.tab(1, text=f"  Fills ({len(rows)} open)  ")

    # ---- Avoid this market (v1.46) ----
    def blocked_path(self):
        return os.path.join(self.p.dir, "blocked_markets.json")

    def avoid_market(self, tree):
        """Block the selected row's market: the bot never picks it again and stops buying there
        (shares held are still sold). Saved in blocked_markets.json next to state\\."""
        sel = tree.selection()
        slug = slug_of_iid(sel[0]) if sel else None
        if not slug:
            messagebox.showinfo("Avoid this market", "Select a row first.")
            return
        if not messagebox.askyesno("Avoid this market?", f"Never pick {pretty_market(slug)} again?\n\n"
                                   "The bot cancels its orders there and makes no new buys; shares held "
                                   "are still sold as usual. Undo it in Blocked markets…"):
            return
        d = read_json(self.blocked_path())
        d = d if isinstance(d, dict) else {}
        d[slug] = {"title": pretty_market(slug), "at": now_local().strftime("%Y-%m-%d %H:%M")}
        self.save_blocked(d)

    def save_blocked(self, d):
        try:
            os.makedirs(self.p.dir, exist_ok=True)
            with open(self.blocked_path() + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1)
            os.replace(self.blocked_path() + ".tmp", self.blocked_path())
        except OSError as e:
            messagebox.showerror("Blocked markets", f"Could not save: {e}")
        self.blocked_btn.config(text=f"Blocked markets ({len(d)})…" if d else "Blocked markets…")

    def show_blocked(self):
        """The markets blocked by hand, with Remove."""
        win = tk.Toplevel(self.root)
        win.title("Blocked markets")
        win.geometry("640x360")
        fr = ttk.Frame(win, padding=12)
        fr.pack(fill="both", expand=True)
        ttk.Label(fr, text="The bot never picks these markets (Avoid this market). Remove one to allow it "
                           "again.", foreground=self.GREY, wraplength=600).pack(anchor="w", pady=(0, 6))
        lb = tk.Listbox(fr, selectmode="extended")
        lb.pack(fill="both", expand=True)

        def fill():
            lb.delete(0, "end")
            d = read_json(self.blocked_path())
            for slug, v in sorted((d if isinstance(d, dict) else {}).items()):
                lb.insert("end", f"{pretty_market(slug)}   (blocked {(v or {}).get('at', '?')})   [{slug}]")

        def remove_sel():
            d = read_json(self.blocked_path())
            d = d if isinstance(d, dict) else {}
            for i in lb.curselection():
                slug = lb.get(i).rpartition("[")[2].rstrip("]")
                d.pop(slug, None)
            self.save_blocked(d)
            fill()
        bar = ttk.Frame(fr)
        bar.pack(fill="x", pady=(8, 0))
        ttk.Button(bar, text="Remove", command=remove_sel).pack(side="left")
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
        fill()

    # ---- Fills tab actions (v1.42) ----
    def no_hedge_path(self):
        return os.path.join(self.p.state_dir, "no_hedge.json")

    def no_hedge_keys(self):
        d = read_json(self.no_hedge_path())
        return set(d) if isinstance(d, dict) else set()

    def selected_fill(self):
        sel = [i for i in self.fill_tree.selection() if i in self.fill_recs]
        return self.fill_recs[sel[0]] if sel else None

    def sync_fill_buttons(self):
        f = self.selected_fill()
        state = "normal" if f is not None else "disabled"
        self.close_btn.config(state=state)
        self.hold_btn.config(state=state, text="Resume hedging" if f is not None and position_key(f)
                             in self.no_hedge_keys() else "Don't hedge (keep holding)")

    def close_position(self, f=None):
        """Ask the running bot to sell the selected position at market (a close-*.req file)."""
        f = f if f is not None else self.selected_fill()
        if f is None:
            return
        if self.mode not in ("running", "paused", "stale", "external", "stop_exit"):
            messagebox.showinfo("Bot not running", "Start the bot first: the running bot sells the "
                                "position (it is the one signed in to Polymarket).")
            return
        name = f"{pretty_market(f.get('market'))} {f.get('token', '')}"
        if not messagebox.askyesno("Close position?", f"Sell the {name} shares now at whatever the order "
                                   "book pays (a market sell)?\n\nThe bot then makes no new buys in that "
                                   "market for the hedge cooldown.", icon="warning"):
            return
        key = position_key(f)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", key)[:120]
        path = os.path.join(self.p.state_dir, f"close-{safe}-{int(time.time())}.req")
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                fh.write(key)
            os.replace(path + ".tmp", path)
        except OSError as e:
            messagebox.showerror("Close position", f"Could not ask the bot: {e}")

    def toggle_no_hedge(self, f=None):
        """Keep the selected position (no hedge, position stop or exit sell), or undo that."""
        f = f if f is not None else self.selected_fill()
        if f is None:
            return
        key = position_key(f)
        d = read_json(self.no_hedge_path())
        d = d if isinstance(d, dict) else {}
        if key in d:
            d.pop(key)
        else:
            d[key] = time.time()
        try:
            os.makedirs(self.p.state_dir, exist_ok=True)
            with open(self.no_hedge_path() + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(d, fh)
            os.replace(self.no_hedge_path() + ".tmp", self.no_hedge_path())
        except OSError as e:
            messagebox.showerror("Don't hedge", f"Could not save: {e}")
        self.render_fills()
        self.sync_order_buttons()

    # ---- Orders tab actions (v1.55) ----
    def bot_running(self, what):
        if self.mode not in ("running", "paused", "stale", "external", "stop_exit"):
            messagebox.showinfo("Bot not running", f"Start the bot first: the running bot {what} (it is "
                                "the one signed in to Polymarket).")
            return False
        return True

    def selected_order(self):
        sel = [i for i in self.ord_tree.selection() if i in self.ord_recs]
        return self.ord_recs[sel[0]] if sel else None

    def sync_order_buttons(self):
        o = self.selected_order()
        state = "normal" if o is not None else "disabled"
        for b in (self.ocancel_btn, self.oclose_btn, self.ohold_btn):
            b.config(state=state)
        self.ohold_btn.config(text="Resume hedging" if o is not None and position_key(o) in self.no_hedge_keys()
                              else "Don't hedge (keep holding)")

    def write_req(self, prefix, body):
        path = os.path.join(self.p.state_dir, f"{prefix}-{int(time.time() * 1000)}.req")
        os.makedirs(self.p.state_dir, exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(path + ".tmp", path)

    def cancel_order(self):
        o = self.selected_order()
        if o is None or not self.bot_running("cancels the order"):
            return
        what = f"{o.get('side')} {o.get('token')} {o.get('size', 0) - o.get('filled', 0):g} @ {o.get('price'):g}"
        note = ("" if o.get("manual") else
                "\n\nThis is one of the bot's own buys: it won't buy this token in this market for 30 min."
                if str(o.get("side", "")).upper() == "BUY" else
                "\n\nThis is one of the bot's own exit sells: it puts it back on the next cycle (use Don't "
                "hedge to keep the shares).")
        if not messagebox.askyesno("Cancel order?", f"Cancel {what} in {pretty_market(o.get('market'))}?" + note):
            return
        try:
            self.write_req("cancel", str(o.get("id") or ""))
        except OSError as e:
            messagebox.showerror("Cancel order", f"Could not ask the bot: {e}")

    def order_markets(self):
        """The markets the bot works in now (slug -> title), for New order."""
        out = {}
        for slug in list(getattr(self.feed, "markets", {}) or {}):
            out[slug] = pretty_market(slug)
        for o in (read_json(os.path.join(self.p.state_dir, "open_orders.json")).get("orders") or []):
            out.setdefault(o.get("market"), pretty_market(o.get("market")))
        out.pop(None, None)
        return out

    def new_order(self):
        """Place an order by hand through the running bot (an order-*.req file)."""
        if not self.bot_running("places the order"):
            return
        markets = self.order_markets()
        if not markets:
            messagebox.showinfo("New order", "The bot has no markets yet. Orders go in markets the bot "
                                "is working in (quoted or holding shares).")
            return
        win = tk.Toplevel(self.root)
        win.title("New order")
        fr = ttk.Frame(win, padding=12)
        fr.pack(fill="both", expand=True)
        slugs = sorted(markets, key=lambda k: markets[k])
        sel = self.selected_order()
        mk = tk.StringVar(value=markets.get(sel.get("market")) if sel and sel.get("market") in markets
                          else markets[slugs[0]])
        tok = tk.StringVar(value=(sel or {}).get("token") or "YES")
        side = tk.StringVar(value="BUY")
        price = tk.StringVar(value=f"{(sel or {}).get('price', '')}")
        size = tk.StringVar(value="")
        post_only = tk.BooleanVar(value=True)
        rows = [("Market", ttk.Combobox(fr, textvariable=mk, values=[markets[k] for k in slugs], width=60,
                                        state="readonly")),
                ("Token", ttk.Combobox(fr, textvariable=tok, values=["YES", "NO"], width=8, state="readonly")),
                ("Side", ttk.Combobox(fr, textvariable=side, values=["BUY", "SELL"], width=8, state="readonly")),
                ("Price (0-1)", ttk.Entry(fr, textvariable=price, width=10)),
                ("Shares", ttk.Entry(fr, textvariable=size, width=10))]
        for i, (lbl, w) in enumerate(rows):
            ttk.Label(fr, text=lbl).grid(row=i, column=0, sticky="w", pady=2)
            w.grid(row=i, column=1, sticky="w", pady=2)
        ttk.Checkbutton(fr, text="Post only (maker: rejected if it would trade right away)",
                        variable=post_only).grid(row=len(rows), column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(fr, text="Good till cancelled. The bot leaves it alone (no re-pricing); if it fills, the "
                           "shares are managed like any position (hedge, exit sell).", foreground=self.GREY,
                  wraplength=460).grid(row=len(rows) + 1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def send():
            slug = next((k for k in slugs if markets[k] == mk.get()), None)
            req, err = order_request(slug, tok.get(), side.get(), price.get(), size.get(), post_only.get())
            if err:
                messagebox.showerror("New order", err, parent=win)
                return
            if not messagebox.askyesno("Place order?", f"{req['side']} {req['size']:g} {req['token']} @ "
                                       f"{req['price']:g} in {markets[slug]}\n\n"
                                       f"{'Cost' if req['side'] == 'BUY' else 'Brings'} "
                                       f"{money(req['price'] * req['size'])}.", parent=win):
                return
            try:
                self.write_req("order", json.dumps(req))
            except OSError as e:
                messagebox.showerror("New order", f"Could not ask the bot: {e}", parent=win)
                return
            win.destroy()
        bar = ttk.Frame(fr)
        bar.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bar, text="Place order", command=send).pack(side="right")
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 6))

    def add_event_row(self, rec):
        ev = rec.get("event")
        if ev in QUIET_EVENTS and not self.show_quotes.get():
            return
        tag = "bad" if ev in ("STOP_LOSS", "position_stop", "step_error", "post_failed", "book_error", "kill_switch",
                              "info_error") else "good" if ev in ("fill", "start",
                                                                  "resumed") \
            else "quiet" if ev in QUIET_EVENTS else ""
        self.ev_seq = getattr(self, "ev_seq", 0) + 1
        self.ev_tree.insert("", 0, iid=f"e{self.ev_seq}|{rec.get('market') or ''}", values=describe(rec),
                            tags=(tag,))

    def rebuild_events(self):
        self.ev_tree.delete(*self.ev_tree.get_children())
        for rec in self.records:
            self.add_event_row(rec)
        kids = self.ev_tree.get_children()
        if len(kids) > MAX_ROWS:
            self.ev_tree.delete(*kids[MAX_ROWS:])

    @staticmethod
    def place_empty(tree, label):
        if tree.get_children():
            label.place_forget()
        else:
            label.place(relx=0.5, rely=0.4, anchor="center")

    # ---- buttons -------------------------------------------------------------
    def start(self):
        if self.mode in ("stop_loss", "stop_exit"):
            s = read_json(self.p.state_file)
            if not messagebox.askyesno(
                    "Start again after the stop-loss?",
                    f"The stop-loss stopped this session at {localize_text(str(s.get('stopped_at', '?')))} "
                    f"(equity {money(s.get('stop_equity'))}).\n\nStart trading again in the same session? "
                    "P&L, Results, fills and deposits carry on; the stop-loss limit then counts from the "
                    "P&L at this moment, so it stops the bot again after a new loss of the same size."):
                return
            touch(os.path.join(self.p.state_dir, "bot.resume"))
            if self.mode == "stop_exit":               # still running (selling): it picks it up now
                self.tick_now()
                return
        elif self.mode not in ("stopped", "crashed"):
            return
        if not FROZEN and not os.path.exists(os.path.join(BASE_DIR, "rewards_bot", "bot.py")):
            messagebox.showerror("rewards_bot not found",
                                 f"Expected rewards_bot\\bot.py next to this panel in:\n{BASE_DIR}")
            return
        mode_env, dry, short = MODES[self.mode_var.get()]
        last = (self.feed.last_start or {}).get("mode")
        if last and last != short and os.path.exists(self.p.state_file):
            if not messagebox.askyesno(
                    "Different mode than the last run",
                    f"The last run was in {MODE_NAMES.get(last, last)} mode and its numbers "
                    f"(stop-loss baseline, P&L) are still in the state folder.\n\n"
                    f"Archive them and start a fresh {MODE_NAMES[short]} test?"):
                return
            if not self.archive_state():
                return
        if self.p.sizable:
            err = self.choice_error(short)
            if err:
                messagebox.showerror("Bankroll", err)
                return
            self.save_choice()
        os.makedirs(self.p.state_dir, exist_ok=True)
        remove(self.p.pause_file)
        remove(self.p.stop_file)
        self.setting_up = True
        self.tick_now()
        if self.in_docker():
            self.start_docker(mode_env, dry, short)
            return

        def work():
            err = None if FROZEN else self.ensure_packages(short == "live")
            self.root.after(0, lambda: self._after_setup(err, mode_env, dry, short))

        threading.Thread(target=work, daemon=True).start()

    def ensure_packages(self, live):
        """Create .venv and install requirements.txt if needed. Returns an error text or None."""
        venv_py = os.path.join(BASE_DIR, ".venv", "Scripts" if WINDOWS else "bin",
                               "python.exe" if WINDOWS else "python")
        mods = "import requests, dotenv, websocket" + (", py_clob_client_v2" if live else "")
        try:
            with open(self.p.log, "a", encoding="utf-8") as log:
                def run(args, timeout):
                    return subprocess.run(args, cwd=BASE_DIR, stdout=log, stderr=subprocess.STDOUT,
                                          stdin=subprocess.DEVNULL, timeout=timeout,
                                          creationflags=NO_WINDOW).returncode
                if not os.path.exists(venv_py):
                    base = venv_base_python()
                    log.write(f"\n===== creating .venv with {' '.join(base)} =====\n")
                    log.flush()
                    if run(base + ["-m", "venv", os.path.join(BASE_DIR, ".venv")], 300) != 0 \
                            or not os.path.exists(venv_py):
                        return "Could not create the .venv folder (see Open log)."
                if run([venv_py, "-c", mods], 60) == 0:
                    return None
                # Dry runs only need requests + dotenv. The live trading client
                # (py-clob-client-v2) pulls in packages that may not build on very new Pythons.
                pkgs = ["-r", "requirements.txt"] if live else list(CORE_PACKAGES)
                log.write(f"\n===== installing {' '.join(pkgs)} =====\n")
                log.flush()
                if run([venv_py, "-m", "pip", "install"] + pkgs, 1200) != 0:
                    if live:
                        return ("Installing the live trading packages failed (see Open log). They "
                                "need Python 3.11-3.13: install Python 3.13 from python.org, delete "
                                "the .venv folder here, and press Start again.")
                    return "Installing the packages failed (see Open log)."
                if run([venv_py, "-c", mods], 60) != 0:
                    return "Packages installed, but the bot still can't import them (see Open log)."
        except (OSError, subprocess.SubprocessError) as e:
            return f"Setup failed: {e!r}"
        return None

    def _after_setup(self, err, mode_env, dry, short):
        self.setting_up = False
        if err:
            messagebox.showerror("Could not prepare the bot", err)
            self.tick_now()
            return
        self.launch(mode_env, dry, short)

    def launch(self, mode_env, dry, short):
        try:
            if os.path.getsize(self.p.log) > LOG_ROTATE_BYTES:
                os.replace(self.p.log, self.p.log.replace(".log", ".previous.log"))
        except OSError:
            pass
        secs = DURATIONS.get(self.duration.get(), 0)
        self.pushed_duration = self.duration.get()
        env = own_process_env()
        env.update(self.p.settings())
        env.update(MODE=mode_env, DRY_RUN=dry, RUN_FOR_S=str(secs), PYTHONUNBUFFERED="1")
        if FROZEN:
            ensure_markets_file()
            args = [sys.executable, "--run-bot"] + self.p.bot_args()
        else:
            args = [bot_python(), "-u", "-m", "rewards_bot.bot", "run"] + self.p.bot_args()
        try:
            log = open(self.p.log, "a", encoding="utf-8")
            log.write(f"\n===== {self.p.title} started from control panel "
                      f"{now_local():%Y-%m-%d %H:%M:%S} ({self.mode_var.get()}, "
                      f"{self.duration.get()}; {self.p.summary()}) =====\n")
            log.flush()
            out = subprocess.DEVNULL if FROZEN else log     # the exe opens the log itself
            proc = subprocess.Popen(args, cwd=BASE_DIR, env=env, stdout=out,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    creationflags=NO_WINDOW, close_fds=True)
            log.close()
        except OSError as e:
            messagebox.showerror("Could not start the bot", repr(e))
            return
        # show "starting" right away; the bot overwrites this on its first cycle
        with open(self.p.status_file, "w", encoding="utf-8") as f:
            json.dump({"state": "starting", "pid": proc.pid, "mode": short, "started": time.time(),
                       "updated": time.time(), "duration": secs}, f)
        self.proc = proc
        self.stop_requested_at = None
        self.root.after(4000, self.check_early_exit)
        self.tick_now()

    def start_docker(self, mode_env, dry, short):
        """Start the bot in Docker behind Mullvad: same settings, same files, its own network."""
        secs = DURATIONS.get(self.duration.get(), 0)
        self.pushed_duration = self.duration.get()
        env = dict(self.p.settings())
        env.update(MODE=mode_env, DRY_RUN=dry, RUN_FOR_S=str(secs), PYTHONUNBUFFERED="1")
        try:
            if os.path.getsize(self.p.log) > LOG_ROTATE_BYTES:
                os.replace(self.p.log, self.p.log.replace(".log", ".previous.log"))
        except OSError:
            pass
        header = (f"\n===== {self.p.title} started from control panel {now_local():%Y-%m-%d %H:%M:%S} "
                  f"({self.mode_var.get()}, {self.duration.get()}; {self.p.summary()}) =====\n")
        status = {"state": "starting", "pid": 0, "docker": True, "mode": short, "started": time.time(),
                  "updated": time.time(), "duration": secs}
        self.dock.running = None                 # forget the last answer: a new container

        def work():
            err = docker_runner.start(BASE_DIR, BUNDLE_DIR, FROZEN, env, self.p.log, header,
                                      self.p.status_file, status)
            self.root.after(0, lambda: self._after_docker(err))

        threading.Thread(target=work, daemon=True).start()

    def _after_docker(self, err):
        self.setting_up = False
        self.stop_requested_at = None
        if err:
            with open(self.p.status_file, "w", encoding="utf-8") as f:
                json.dump({"state": "crashed", "docker": True, "error": err.splitlines()[-1][:200],
                           "updated": time.time()}, f)
            messagebox.showerror("Could not start the bot in Docker", err)
        self.tick_now()

    def check_early_exit(self):
        """The bot exits right away on a bad .env or an active stop-loss: say why."""
        proc = self.proc
        if proc is None or proc.poll() is None:
            return
        st = read_json(self.p.status_file)
        if st.get("state") == "starting":
            tail = "\n".join(tail_lines(self.p.log, 6))
            with open(self.p.status_file, "w", encoding="utf-8") as f:
                json.dump({"state": "crashed", "error": (tail.splitlines() or ["?"])[-1][:200],
                           "updated": time.time()}, f)
            messagebox.showerror("The bot stopped right away", tail or "See Open log.")
        self.tick_now()

    def toggle_pause(self):
        if self.mode == "paused":
            remove(self.p.pause_file)
        elif self.mode == "running":
            touch(self.p.pause_file)
        self.tick_now()

    def stop(self):
        if self.mode == "external":
            if not messagebox.askyesno(
                    "Stop the bot?",
                    "This bot was started outside the panel (for example from PowerShell).\n"
                    "The panel will ask it to stop; an older version of the bot that does not "
                    "understand the request can be force-stopped after 30 seconds.\n\n"
                    "Stop it now?"):
                return
            touch(self.p.stop_file)
            remove(self.p.pause_file)
            self.stop_requested_at = time.time()
        elif self.mode in ("running", "paused", "starting", "stale"):
            touch(self.p.stop_file)
            remove(self.p.pause_file)
            self.stop_requested_at = time.time()
            if self.mode == "starting":
                if self.status.get("docker"):
                    threading.Thread(target=docker_runner.stop_container,
                                     args=(BASE_DIR, BUNDLE_DIR, FROZEN), daemon=True).start()
                else:
                    force_kill(int(self.status.get("pid", 0)))
        self.tick_now()

    def archive_state(self):
        """Move state/ to state_archive/<time>/ so the next run starts from scratch."""
        if not os.path.isdir(self.p.state_dir):
            return True
        dest = os.path.join(self.p.archive, now_local().strftime("%Y-%m-%d_%H%M%S"))
        try:
            os.makedirs(self.p.archive, exist_ok=True)
            shutil.move(self.p.state_dir, dest)
        except OSError as e:
            messagebox.showerror("Could not archive the state folder", repr(e))
            return False
        self.feed.reset()
        self.records.clear()
        for t in (self.ev_tree, self.fill_tree, self.mk_tree):
            t.delete(*t.get_children())
        self.fills_shown = 0
        self.fill_recs = {}
        self.hist_at = 0.0                     # reload the trade history
        return True

    def kill_switch(self):
        """Stop the bot, cancel every order and sell every position at the market."""
        if not messagebox.askyesno(
                "Kill switch: sell everything?",
                "This stops the bot, cancels all open orders and sells EVERY position in the "
                "Polymarket account right away at whatever the order book pays, usually at a "
                "loss.\n\nSell everything now?", icon="warning"):
            return
        if self.mode in ("running", "paused", "stale", "external"):
            # The running bot is signed in already: it sells everything at once and stops (v1.20+).
            touch(self.p.kill_file)
            remove(self.p.pause_file)
            self.kill_file_at = time.time()
        else:
            self.kill_pending = True
            if self.mode == "starting":
                touch(self.p.stop_file)
                self.stop_requested_at = time.time()
        self.tick_now()

    def run_kill_if_due(self):
        """Once the bot has stopped (its shutdown cancels all orders), start the one-off
        process that sells every position."""
        if self.kill_file_at:
            if not os.path.exists(self.p.kill_file):
                self.kill_file_at = 0.0          # the bot took it and is selling
            elif time.time() - self.kill_file_at > 6:
                # An older bot that does not know the kill file: stop it, then sell from a new process.
                remove(self.p.kill_file)
                self.kill_file_at = 0.0
                self.kill_pending = True
                touch(self.p.stop_file)
                self.stop_requested_at = time.time()
        if not self.kill_pending or self.mode not in ("stopped", "crashed", "stop_loss"):
            return
        self.kill_pending = False
        env = own_process_env()
        env.update(self.p.settings())
        env.update(MODE="", DRY_RUN="false", KILL_SWITCH="1", PYTHONUNBUFFERED="1")
        env.pop("BANKROLL", None)
        if self.in_docker():                 # sell through the VPN too, from a one-off container
            settings = dict(self.p.settings())
            settings.pop("BANKROLL", None)

            def work():                      # may first wait for Docker Desktop to open
                try:
                    with open(self.p.log, "a", encoding="utf-8") as log:
                        log.write(f"\n===== KILL SWITCH from control panel {now_local():%Y-%m-%d %H:%M:%S} "
                                  "(Docker + Mullvad): cancel all orders, sell every position =====\n")
                    docker_runner.kill(BASE_DIR, BUNDLE_DIR, FROZEN, settings, self.p.log)
                except OSError as e:
                    msg = str(e)
                    self.root.after(0, lambda: messagebox.showerror("Kill switch failed to start", msg))

            threading.Thread(target=work, daemon=True).start()
            self.kill_started = time.time()
            return
        if FROZEN:
            args = [sys.executable, "--run-bot"] + self.p.bot_args()
        else:
            args = [bot_python(), "-u", "-m", "rewards_bot.bot", "kill"] + self.p.bot_args()
        try:
            with open(self.p.log, "a", encoding="utf-8") as log:
                log.write(f"\n===== KILL SWITCH from control panel {now_local():%Y-%m-%d %H:%M:%S}: "
                          "cancel all orders, sell every position =====\n")
                log.flush()
                subprocess.Popen(args, cwd=BASE_DIR, env=env,
                                 stdout=subprocess.DEVNULL if FROZEN else log,
                                 stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 creationflags=NO_WINDOW, close_fds=True)
        except OSError as e:
            messagebox.showerror("Kill switch failed to start", repr(e))
            return
        self.kill_started = time.time()

    def new_test(self):
        if self.mode not in ("stopped", "crashed", "stop_loss"):
            return
        if messagebox.askyesno(
                "Reset the session?",
                "This moves the current state folder (P&L, fills, stop-loss baseline, logs of "
                "this run) to state_archive\\ and resets everything to zero.\n\nContinue?"):
            if self.archive_state():
                if self.hist is not None:            # the cards count from zero until the next cycle
                    self.hist["start"], self.hist["session_paid"] = None, {}
                self.hist_at = 0.0                   # and reload the history now
                self.tick_now()

    def tick_now(self):
        self.mode = self.compute_mode()
        self.render()

    # ---- bankroll box (live tab) ----------------------------------------------
    def choice_path(self):
        return os.path.join(self.p.dir, "panel_settings.json")

    def load_choice(self):
        d = read_json(self.choice_path())
        default = WHOLE_BALANCE if "Live (REAL MONEY)" in self.p.modes else "25"
        return {"bankroll": str(d.get("bankroll") or default),
                "stop_loss": str(d.get("stop_loss") or DEFAULT_STOP),
                "position_stop": str(d.get("position_stop") or POSITION_STOP_OFF),
                "max_markets": str(d.get("max_markets") or DEFAULT_MARKETS),
                # v1.63: a saved "3 min" (the old default) moves to 60 min once
                "hedge": DEFAULT_HEDGE if not d.get("v163") and str(d.get("hedge") or "3 min") == "3 min"
                else str(d.get("hedge") or DEFAULT_HEDGE),
                # v1.61: saved "off" from before is moved to 1 tick once (marker written on the next save)
                "back": DEFAULT_BACK if not d.get("v161") and str(d.get("back") or "off") == "off"
                else str(d.get("back") or DEFAULT_BACK),
                "run_for": d.get("run_for") if d.get("run_for") in DURATIONS else "Until I press Stop"}

    def save_choice(self):
        try:
            os.makedirs(self.p.dir, exist_ok=True)
            with open(self.choice_path(), "w", encoding="utf-8") as f:
                json.dump({"bankroll": self.bank_var.get().strip(),
                           "stop_loss": self.stop_var.get().strip(),
                           "position_stop": self.pstop_var.get().strip(),
                           "max_markets": self.markets_var.get().strip(),
                           "hedge": self.hedge_var.get().strip(),
                           "back": self.back_var.get().strip(),
                           "run_for": self.duration.get(), "v161": True, "v163": True}, f)
        except OSError:
            pass

    def parse_markets(self):
        """The Max markets box as a whole number 1-20 (ValueError otherwise)."""
        n = int(float(self.markets_var.get().strip() or DEFAULT_MARKETS))
        if n < 1:
            raise ValueError("1 or more")
        return n

    def parse_choice(self):
        """None for the whole balance, else the amount in dollars (ValueError if not a number)."""
        txt = self.bank_var.get().strip()
        if txt.lower() in (WHOLE_BALANCE.lower(), "all", ""):
            return None
        return float(txt.replace("$", "").replace(",", "."))

    def choice_error(self, short=None):
        """What is wrong with the Bankroll / Stop-loss boxes, or None."""
        try:
            amount = self.parse_choice()
        except ValueError:
            return "Bankroll: type an amount in dollars, e.g. 25, or pick Whole balance."
        if short is None:
            short = MODES[self.mode_var.get()][2]
        if amount is None and short == "dry":
            return ("Bankroll: Whole balance needs the real account, so it only works in Live "
                    "mode. Type an amount (e.g. 25) for dry runs.")
        if amount is not None and amount < 5:
            return "Bankroll: use at least $5 (most markets need 20 shares, about $2-6 on one side)."
        try:
            self.parse_markets()
        except ValueError:
            return "Max markets: type a whole number, 1 or more."
        try:
            hedge_minutes(self.hedge_var.get())
        except ValueError:
            return "Hedge after: type off or any number of minutes, like 60 (or 2h)."
        try:
            back_ticks(self.back_var.get())
        except ValueError:
            return "Back off: type off or a whole number of ticks from 1 to 5."
        stop = self.stop_var.get().strip()
        try:
            loss = stop_loss_usd(stop, amount if amount is not None else 100.0)
        except ValueError:
            return "Stop-loss: type a percent like 10% or a dollar amount like 3."
        if loss <= 0:
            return "Stop-loss: it has to be more than 0."
        if stop.endswith("%") and loss > (amount if amount is not None else 100.0):
            return "Stop-loss: use 100% or less."
        if amount is not None and loss > amount:
            return f"Stop-loss: ${loss:g} is more than the ${amount:g} bankroll."
        if not position_stop_ok(self.pstop_var.get()):
            return "Position stop: type off, cents under the buy price like 5c, or a percent like 30%."
        return None

    def apply_choice(self):
        """Turn the Bankroll box into the bot's settings (spread over 4 markets)."""
        try:
            amount = self.parse_choice()
        except ValueError:
            return
        stop = self.stop_var.get().strip() or DEFAULT_STOP
        pstop = self.pstop_var.get().strip()
        pstop = "" if not position_stop_ok(pstop) or pstop.lower() == POSITION_STOP_OFF else pstop
        try:
            markets = self.parse_markets()
        except ValueError:
            return
        try:
            hedge = f"{hedge_minutes(self.hedge_var.get()):g}"
            back = str(back_ticks(self.back_var.get()))
        except ValueError:
            return
        if amount is None:
            self.p.chosen = {"BANKROLL": "all", "MAX_MARKETS": str(markets), "STOP_LOSS": stop,
                             "POSITION_STOP": pstop, "HEDGE_AFTER_MIN": hedge, "BACK_TICKS": back}
            return
        try:
            from_cfg = live_sizing(amount, markets=markets, stop_loss=stop)
        except ValueError:
            return
        self.p.chosen = {k.upper(): f"{v:g}" for k, v in from_cfg.items()}
        self.p.chosen["POSITION_STOP"] = pstop
        self.p.chosen["HEDGE_AFTER_MIN"] = hedge
        self.p.chosen["BACK_TICKS"] = back

    def schedule_push(self):
        """While the bot runs, send the boxes to it 1 s after the last change (so a half-typed
        "1" on the way to "15%" is never applied)."""
        if self.p.sizable and hasattr(self, "back_var") and not self.choice_error():
            self.save_choice()                 # every valid change is the new default
        if self.mode not in ("running", "paused", "stale", "external"):
            return
        if self.push_after is not None:
            self.root.after_cancel(self.push_after)
        self.push_after = self.root.after(1000, self.push_settings)

    def push_settings(self):
        self.push_after = None
        if self.mode not in ("running", "paused", "stale", "external"):
            return
        payload = {"at": time.time()}
        if self.p.sizable:
            if self.choice_error():
                return                         # shown in the panel; nothing sent until it is valid
            amount = self.parse_choice()
            pstop = self.pstop_var.get().strip()
            payload.update(bankroll="all" if amount is None else f"{amount:g}",
                           max_markets=self.parse_markets(),
                           hedge_after_min=hedge_minutes(self.hedge_var.get()),
                           back_ticks=back_ticks(self.back_var.get()),
                           stop_loss=self.stop_var.get().strip() or DEFAULT_STOP,
                           position_stop="" if pstop.lower() == POSITION_STOP_OFF else pstop)
            self.save_choice()
        if self.duration.get() != self.pushed_duration:
            payload["run_for_s"] = DURATIONS.get(self.duration.get(), 0)
            self.pushed_duration = self.duration.get()
        try:
            os.makedirs(self.p.state_dir, exist_ok=True)
            tmp = os.path.join(self.p.state_dir, "live_settings.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, os.path.join(self.p.state_dir, "live_settings.json"))
        except OSError as e:
            messagebox.showerror("Could not send the settings", repr(e))

    def open_folder(self):
        os.makedirs(self.p.dir, exist_ok=True)
        open_path(self.p.dir)

    def is_running(self):
        return self.mode in ("running", "paused", "starting", "stale", "stopping", "external")

    def open_file(self, path):
        if os.path.exists(path):
            open_path(path)
        else:
            messagebox.showinfo("Nothing yet", f"{os.path.basename(path)} does not exist yet.")

def calendar_weeks(rows, year, month):
    """v1.53 P&L calendar: the month as weeks (Mon-Sun) of (day number or 0 outside the month,
    that day's By-day row or None)."""
    import calendar as _cal
    by = {r["day"]: r for r in rows or []}
    out = []
    for week in _cal.Calendar(firstweekday=0).monthdayscalendar(year, month):
        out.append([(d, by.get(f"{year:04d}-{month:02d}-{d:02d}") if d else None) for d in week])
    return out


def cumulative_pnl(rows):
    """v1.53 P&L graph: (day, cumulative trading P&L, cumulative total = trading + rewards received),
    oldest first, from the By-day rows (deposits are not in them)."""
    out, tr, tot = [], 0.0, 0.0
    rows = sorted(rows or [], key=lambda r: r["day"])
    if rows:                                   # v1.58: both lines start at $0, the day before the first
        try:
            out.append(((datetime.strptime(rows[0]["day"], "%Y-%m-%d") - timedelta(days=1))
                        .strftime("%Y-%m-%d"), 0.0, 0.0))
        except ValueError:
            pass
    for r in rows:
        tr += r["trading"]
        tot += r["total"]
        out.append((r["day"], tr, tot))
    return out


# ---- v1.57 Results charts: the data behind each one (pure functions, tested) ----
def toggle_hidden(hidden, key):
    """Click on a legend entry: hide that series, or show it again."""
    hidden = set(hidden)
    hidden.symmetric_difference_update({key})
    return hidden


def month_key(y, m):
    return f"{y:04d}-{m:02d}"


def rewards_vs_fills(rows, y, m):
    """Per day of the calendar's month: (day, rewards received, trading P&L, net), oldest first."""
    mk = month_key(y, m)
    return [(r["day"], r.get("received") or 0.0, r["trading"], (r.get("received") or 0.0) + r["trading"])
            for r in sorted(rows or [], key=lambda r: r["day"]) if r["day"].startswith(mk)]


def market_rewards(paid_by_market, est_by_market, factor, y, m):
    """Rewards per market in the month: Polymarket's own per-market split where the bot logged it
    for that day, else the bot's estimate x the calibration factor. {slug: ($, estimated?)}."""
    mk, out = month_key(y, m), {}
    days = set(paid_by_market or {}) | set(est_by_market or {})
    for d in sorted(days):
        if not d.startswith(mk):
            continue
        real = (paid_by_market or {}).get(d)
        src, est = (real, False) if real else ((est_by_market or {}).get(d) or {}, True)
        for slug, usd in src.items():
            v, e = out.get(slug, (0.0, False))
            out[slug] = (v + (usd * (factor if est else 1.0)), e or est)
    return out


def market_pnl(closed, rewards, y, m, n=15):
    """P&L by market in the month: trading (closed trades, by the day they closed) + rewards.
    Returns [(slug, trading, rewards, estimated?)]: the n best and n worst by net, best first."""
    mk, trading = month_key(y, m), {}
    for t in closed or []:
        if local_day(t.get("closed") or 0).startswith(mk):
            trading[t.get("slug", "?")] = trading.get(t.get("slug", "?"), 0.0) + (t.get("pnl") or 0.0)
    rows = [(s, trading.get(s, 0.0), (rewards.get(s) or (0.0, False))[0], (rewards.get(s) or (0.0, False))[1])
            for s in set(trading) | set(rewards)]
    rows.sort(key=lambda r: r[1] + r[2], reverse=True)
    if len(rows) > 2 * n:
        rows = rows[:n] + rows[-n:]
    return rows


def read_markets_daily(folder, y, m):
    """data/markets_daily/<day>.csv rows of the month, summed per market: {slug: {hours, fills, est}}."""
    out = {}
    d = os.path.join(folder, "markets_daily")
    try:
        names = sorted(f for f in os.listdir(d) if f.startswith(month_key(y, m)) and f.endswith(".csv"))
    except OSError:
        return out
    for name in names:
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    try:
                        secs = float(r.get("secs_two_sided") or 0) + float(r.get("secs_one_sided") or 0)
                        x = out.setdefault(r["market"], {"hours": 0.0, "fills": 0, "est": 0.0})
                        x["hours"] += secs / 3600
                        x["fills"] += int(float(r.get("fills") or 0))
                        x["est"] += float(r.get("est_rewards") or 0)
                    except (KeyError, ValueError):
                        continue
        except OSError:
            continue
    return out


def scatter_points(daily, pnl_rows, factor=1.0):
    """One dot per market quoted for at least 15 min: (slug, fills per hour quoted, rewards per hour
    quoted, hours quoted, net). Rewards from P&L by market where known, else markets_daily's
    estimate x the calibration factor."""
    by = {s: (t, r) for s, t, r, _ in pnl_rows or []}
    out = []
    for slug, x in (daily or {}).items():
        h = x["hours"]
        if h < 0.25:
            continue
        t, r = by.get(slug, (0.0, None))
        if r is None or r == 0:
            r = x["est"] * factor
        out.append((slug, x["fills"] / h, r / h, h, t + r))
    return out


def heat_cells(closed, y, m):
    """Hour of day x weekday (panel time, UTC-3) of the month's closed trades, by when they opened
    (our buy filled): {(weekday 0=Mon, hour): (fill losses $, trades)}."""
    mk, out = month_key(y, m), {}
    for t in closed or []:
        ts = t.get("opened") or 0
        if not local_day(ts).startswith(mk):
            continue
        d = datetime.fromtimestamp(ts, LOCAL_TZ)
        loss, n = out.get((d.weekday(), d.hour), (0.0, 0))
        out[(d.weekday(), d.hour)] = (loss + min(0.0, t.get("pnl") or 0.0), n + 1)
    return out


def pnl_color(v, scale):
    """Green for profit, red for loss, stronger the bigger the day; light grey for ~0."""
    if v is None:
        return "#f1f3f4"
    if abs(v) < 0.005:
        return "#e8eaed"
    k = min(1.0, abs(v) / scale) if scale > 0 else 1.0
    lo, hi = ((232, 245, 233), (30, 142, 62)) if v > 0 else ((252, 232, 230), (197, 34, 31))
    return "#%02x%02x%02x" % tuple(int(a + (b - a) * (0.25 + 0.75 * k)) for a, b in zip(lo, hi))


class ResultsTab:
    """Lifetime results: every session of the live bot, with totals. Read from the state folders and state_archive\\ on disk."""
    COLS = [("session", "Session started", 130), ("time", "Run time", 70),
            ("start", "Start equity", 80), ("end", "End equity", 80),
            ("dep", "Deposits", 75), ("pnl", "Trading P&L", 80),
            ("received", "Rewards received", 105),
            ("total", "Total", 70), ("roi", "ROI", 65), ("perh", "$/hour", 65),
            ("dd", "Max drawdown", 90), ("deployed", "Avg deployed", 85),
            ("rpd", "Reward/$/day", 85), ("ppf", "P&L per fill", 80), ("fills", "Fills (buys)", 80),
            ("hk", "Hedges / kills", 90), ("markets", "Markets", 65)]

    DCOLS = [("day", "Day", 110), ("trading", "Trading P&L", 95),
             ("received", "Rewards received", 115), ("total", "Total", 85), ("run", "Bot run time", 90),
             ("fills", "Fills (buys)", 90), ("dep", "Deposits", 80), ("end", "Equity at day end", 120)]

    TCOLS = [("date", "Date", 150), ("type", "Type", 190), ("usdc", "Amount", 80),
             ("net", "Net put in", 90), ("what", "Details", 520)]

    def __init__(self, app, frame):
        self.app, self.frame = app, frame
        top = ttk.Frame(frame, padding=(16, 12, 16, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Lifetime results", font=(app.font, 16, "bold")).pack(side="left")
        ttk.Button(top, text="Refresh", command=self.refresh).pack(side="right")
        self.cards = ttk.Frame(frame, padding=(16, 4, 16, 8))
        self.cards.pack(fill="x")
        self.card_lbls = {}
        for i, prof in enumerate(PROFILES):
            box = tk.Frame(self.cards, bd=1, relief="solid", padx=12, pady=8, bg="white")
            box.grid(row=0, column=i, sticky="nsew", padx=(0, 12))
            self.cards.columnconfigure(i, weight=1)
            tk.Label(box, text=prof.title, bg="white", fg="#5f6368",
                     font=(app.font, 10)).pack(anchor="w")
            big = tk.Label(box, text="-", bg="white", font=(app.font, 18, "bold"))
            big.pack(anchor="w")
            sub = tk.Label(box, text="", bg="white", fg="#5f6368", font=(app.font, 9),
                           justify="left")
            sub.pack(anchor="w")
            self.card_lbls[prof.key] = (big, sub)
        inner = ttk.Notebook(frame)
        inner.pack(fill="both", expand=True, padx=16, pady=(0, 8))
        sess_tab = ttk.Frame(inner, padding=(0, 6, 0, 0))
        day_tab = ttk.Frame(inner, padding=(0, 6, 0, 0))
        inner.add(sess_tab, text="  Sessions  ")
        inner.add(day_tab, text="  By day  ")
        frame = sess_tab
        cols_path = os.path.join(PROFILES[0].dir, "column_widths.json")
        # v1.58: one row above the By-day table, as in v1.56: calendar | cumulative P&L (about
        # square) | rewards vs fills. Click a legend entry to hide or show that series. P&L by
        # market, fills vs rewards per hour and fill losses by hour open in their own window
        # (More charts).
        row1 = ttk.Frame(day_tab)
        row1.pack(fill="x", pady=(0, 6))
        lower = day_tab
        calf = ttk.Frame(row1)
        calf.pack(side="left", padx=(0, 12))
        nav = ttk.Frame(calf)
        nav.pack(fill="x")
        ttk.Button(nav, text="<", width=3, command=lambda: self.move_month(-1)).pack(side="left")
        self.month_lbl = ttk.Label(nav, text="", font=(app.font, 11, "bold"), anchor="center")
        self.month_lbl.pack(side="left", fill="x", expand=True)
        ttk.Button(nav, text=">", width=3, command=lambda: self.move_month(1)).pack(side="right")
        self.cal = tk.Canvas(calf, width=7 * 62 + 2, height=6 * 44 + 24, bg="white", highlightthickness=0)
        self.cal.pack()
        side = 6 * 44 + 54                            # about square, as tall as the calendar
        mk = lambda parent, w, h=side: tk.Canvas(parent, width=w, height=h, bg="white", highlightthickness=0)
        self.graph = mk(row1, side + 30)
        self.rvf = mk(row1, side + 110)
        self.side = side
        self.mkt = self.scat = self.heat = self.more = None    # the More charts window, while open
        for c in (self.graph, self.rvf):
            c.pack(side="left", padx=(0, 12), anchor="n")
        self.more_btn = ttk.Button(row1, text="More charts", command=self.toggle_more)
        self.more_btn.pack(side="left", anchor="n")
        self.hidden = {}                              # chart -> legend entries hidden by a click
        self.hist = {}
        self.data_dir = ""
        self.day_rows = []
        today = datetime.now()
        self.month = (today.year, today.month)
        dwrap = ttk.Frame(lower)
        dwrap.pack(fill="both", expand=True)
        self.dtree = ttk.Treeview(dwrap, columns=[c[0] for c in self.DCOLS], show="headings")
        for key, title, w in self.DCOLS:
            self.dtree.heading(key, text=title)
            self.dtree.column(key, width=w, anchor="w" if key == "day" else "e")
        dsb = ttk.Scrollbar(dwrap, orient="vertical", command=self.dtree.yview)
        self.dtree.configure(yscrollcommand=dsb.set)
        self.dtree.pack(side="left", fill="both", expand=True)
        dsb.pack(side="right", fill="y")
        self.dtree.tag_configure("total", font=(app.font, 10, "bold"), background="#eef3fb")
        self.dtree.tag_configure("pos", foreground="#1e8e3e")
        self.dtree.tag_configure("neg", foreground="#c5221f")
        ttk.Label(lower, text="Days are UTC-3 (São Paulo). Trading = how much the P&L changed that day (deposits / "
                              "withdrawals left out) minus reward payouts that landed that day (positions at mid). "
                              "Rewards received = what Polymarket sent for that date's rewards (its days are UTC; "
                              "it pays just after midnight UTC, 21:00 here, so today's rewards show tonight). "
                              "Total = trading + rewards received. Bot run time = hours the bot ran that day. "
                              "Rewards vs fills and More charts follow the calendar's month.",
                  foreground="#5f6368", wraplength=1100, justify="left",
                  padding=(0, 6, 0, 4)).pack(anchor="w")
        enable_columns(self.dtree, "results_days", cols_path)
        wrap = ttk.Frame(frame, padding=(0, 0, 0, 12))
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=[c[0] for c in self.COLS], show="headings")
        for key, title, w in self.COLS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=w, anchor="w" if key == "session" else "e")
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        hs = ttk.Scrollbar(wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=hs.set)
        hs.pack(side="bottom", fill="x")
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.tag_configure("total", font=(app.font, 10, "bold"), background="#eef3fb")
        self.tree.tag_configure("pos", foreground="#1e8e3e")
        self.tree.tag_configure("neg", foreground="#c5221f")
        enable_columns(self.tree, "results", cols_path)
        tf = ttk.Frame(frame, padding=(0, 0, 0, 8))
        tf.pack(fill="x")
        ttk.Label(tf, text="Deposits & withdrawals", font=(app.font, 12, "bold")).pack(anchor="w")
        self.money_lbl = ttk.Label(tf, text="", foreground="#5f6368", justify="left", wraplength=1100)
        self.money_lbl.pack(anchor="w", pady=(0, 4))
        self.ttree = ttk.Treeview(tf, columns=[c[0] for c in self.TCOLS], show="headings", height=5)
        for key, title, w in self.TCOLS:
            self.ttree.heading(key, text=title)
            self.ttree.column(key, width=w, anchor="e" if key in ("usdc", "net") else "w",
                              stretch=key == "what")
        tsb = ttk.Scrollbar(tf, orient="vertical", command=self.ttree.yview)
        self.ttree.configure(yscrollcommand=tsb.set)
        self.ttree.pack(side="left", fill="x", expand=True)
        tsb.pack(side="right", fill="y")
        self.ttree.tag_configure("pos", foreground="#1e8e3e")
        self.ttree.tag_configure("neg", foreground="#c5221f")
        self.ttree.tag_configure("gap", foreground="#5f6368")
        enable_columns(self.ttree, "results_money", cols_path)
        ttk.Label(frame, text="Total = trading P&L (positions at mid) + rewards received: what Polymarket "
                              "actually sent to the wallet (after midnight UTC), split over the sessions that "
                              "earned it. Reward/$/day = received ÷ avg $ in orders and shares ÷ days run. "
                              "A session ends at Reset session.", foreground="#5f6368", wraplength=1100,
                  justify="left", padding=(0, 0, 0, 10)).pack(anchor="w")
        self.last = 0.0

    def refresh(self):
        self.last = time.time()
        self.tree.delete(*self.tree.get_children())
        self.ttree.delete(*self.ttree.get_children())
        self.dtree.delete(*self.dtree.get_children())
        self.money_lbl.config(text="")
        # the paper bots are left out (removed in v1.30; their files stay on disk)
        for prof in PROFILES:
            sess = all_sessions(prof)
            if not sess:
                if prof.key in self.card_lbls:
                    big, sub = self.card_lbls[prof.key]
                    big.config(text="-", fg="black")
                    sub.config(text="no sessions yet")
                continue
            panel = next((p for p in self.app.panels if p.p.key == prof.key), None)
            hist = getattr(panel, "hist", None) or {}
            received = hist.get("received")
            split_received(sess, received)
            missed_transfers(sess, hist.get("flows"))
            exclude_payouts(sess, received)
            for sm in sess:
                if received is None:
                    sm["received"] = None
            count_received(sess)
            for sm in sess:
                self.tree.insert("", "end", values=self.row(sm),
                                 tags=("pos" if sm["total"] > 0.004 else
                                       "neg" if sm["total"] < -0.004 else "",))
            tot = self.totals(sess)
            tot["received"] = None if received is None else sum(u for _, u in received)
            count_received(sess, tot)
            self.tree.insert("", "end", values=self.row(tot, label=f"Total · {len(sess)} session"
                                                                   f"{'s' * (len(sess) != 1)}"),
                             tags=("total",))
            self.show_transfers(sess)
            self.hist, self.data_dir = hist, os.path.join(prof.dir, "data")
            self.show_days(sess, received)
            if prof.key in self.card_lbls:
                big, sub = self.card_lbls[prof.key]
                big.config(text=money(tot["total"], True),
                           fg="#1e8e3e" if tot["total"] > 0.004 else "#c5221f"
                           if tot["total"] < -0.004 else "black")
                roi = f"{tot['roi']:+.2%}" if tot["roi"] is not None else "-"
                ph = money(tot["per_h"], True) + "/h" if tot["per_h"] is not None else "-"
                sub.config(text=f"ROI {roi}  ·  {ph}  ·  {human_duration(tot['secs'])} run\n"
                                f"trading {money(tot['pnl'], True)}  ·  rewards received "
                                f"{money(tot['received']) if tot['received'] is not None else '-'}"
                                f"  ·  {tot['fills']} fills  ·  "
                                f"sessions won/lost {tot['won']}/{tot['lost']}")
        apply_sort(self.tree)
        apply_sort(self.ttree)

    def move_month(self, step):
        y, m = self.month
        m += step
        y, m = (y - 1, 12) if m < 1 else (y + 1, 1) if m > 12 else (y, m)
        self.month = (y, m)
        self.draw_charts()

    def draw_calendar(self):
        c, rows = self.cal, self.day_rows
        c.delete("all")
        y, m = self.month
        self.month_lbl.config(text=datetime(y, m, 1).strftime("%B %Y"))
        scale = max([abs(r["total"]) for r in rows] + [0.01])
        W, H = 62, 44
        for i, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            c.create_text(i * W + W / 2 + 1, 10, text=name, fill="#5f6368", font=(self.app.font, 8))
        month_total = 0.0
        for wi, week in enumerate(calendar_weeks(rows, y, m)):
            for di, (d, r) in enumerate(week):
                if not d:
                    continue
                x0, y0 = di * W + 1, 22 + wi * H
                v = r["total"] if r else None
                month_total += v or 0.0
                c.create_rectangle(x0, y0, x0 + W - 3, y0 + H - 3, fill=pnl_color(v, scale), outline="#dadce0")
                c.create_text(x0 + 5, y0 + 4, text=str(d), anchor="nw", fill="#3c4043", font=(self.app.font, 8))
                if r:
                    c.create_text(x0 + W / 2 - 1, y0 + H / 2 + 5, text=money(v, True),
                                  fill="black", font=(self.app.font, 9, "bold"))
        self.month_lbl.config(text=f"{datetime(y, m, 1):%B %Y}   {money(month_total, True)}")

    def toggle_more(self):
        """More charts: P&L by market, fills vs rewards per hour quoted and fill losses by hour, in
        their own window. The button opens it, or closes it when open."""
        if self.more is not None:
            self.close_more()
            return
        win = tk.Toplevel(self.frame)
        win.title("More charts")
        win.protocol("WM_DELETE_WINDOW", self.close_more)
        side = self.side
        mk = lambda w: tk.Canvas(win, width=w, height=side + 60, bg="white", highlightthickness=0)
        self.mkt, self.scat, self.heat = mk(7 * 62 + 2), mk(side + 30), mk(side + 110)
        for c in (self.mkt, self.scat, self.heat):
            c.pack(side="left", padx=6, pady=6, anchor="n")
        self.more = win
        self.more_btn.config(text="Hide more charts")
        self.draw_charts()

    def close_more(self):
        if self.more is not None:
            try:
                self.more.destroy()
            except Exception:
                pass
        self.more = self.mkt = self.scat = self.heat = None
        self.more_btn.config(text="More charts")

    def draw_charts(self):
        for f, c in ((self.draw_calendar, self.cal), (self.draw_graph, self.graph), (self.draw_rvf, self.rvf),
                     (self.draw_markets, self.mkt), (self.draw_scatter, self.scat), (self.draw_heat, self.heat)):
            if c is None:                             # More charts closed
                continue
            try:
                f()
            except Exception as e:                    # one chart's bad data must not blank the others
                c.create_text(8, 40, anchor="nw", text=f"could not draw: {e!r}"[:120], fill="#c5221f",
                              font=(self.app.font, 8))

    def legend(self, c, chart, items, x, y, redraw):
        """Legend entries, right-aligned from x: click one to hide / show its series (greyed while
        hidden). items: [(key, label, color)]."""
        hidden = self.hidden.get(chart, set())
        for key, label, color in reversed(items):
            off = key in hidden
            tag = f"lg_{chart}_{key}"
            t = c.create_text(x, y, text=label, anchor="e", fill="#bdc1c6" if off else "#3c4043",
                              font=(self.app.font, 8, "overstrike" if off else "normal"), tags=(tag,))
            x0 = c.bbox(t)[0] if c.bbox(t) else x - 7 * len(label)
            c.create_rectangle(x0 - 12, y - 4, x0 - 4, y + 4, fill="#e8eaed" if off else color,
                               outline="", tags=(tag,))
            c.tag_bind(tag, "<Button-1>", lambda e, k=key: self.toggle(chart, k, redraw))
            c.tag_bind(tag, "<Enter>", lambda e: c.config(cursor="hand2"))
            c.tag_bind(tag, "<Leave>", lambda e: c.config(cursor=""))
            x = x0 - 22

    def toggle(self, chart, key, redraw):
        self.hidden[chart] = toggle_hidden(self.hidden.get(chart, set()), key)
        redraw()

    def axes(self, c, w, h, lo, hi, L=52, R=12, T=30, B=26, fmt=None):
        """Horizontal grid with $ labels; returns Y(v)."""
        if hi - lo < 0.01:
            lo, hi = lo - 1, hi + 1
        Y = lambda v: T + (h - T - B) * (hi - v) / (hi - lo)
        for k in range(5):
            v = lo + (hi - lo) * k / 4
            c.create_line(L, Y(v), w - R, Y(v), fill="#f1f3f4")
            c.create_text(L - 6, Y(v), text=(fmt or (lambda v: money(v, True)))(v), anchor="e", fill="#5f6368",
                          font=(self.app.font, 8))
        if lo < 0 < hi:
            c.create_line(L, Y(0), w - R, Y(0), fill="#9aa0a6", dash=(3, 2))
        return Y

    def size(self, c):
        return max(200, int(c.cget("width"))), max(160, int(c.cget("height")))

    def draw_graph(self):
        """Cumulative P&L, every day so far (not only the month)."""
        g = self.graph
        g.delete("all")
        pts = cumulative_pnl(self.day_rows)
        w, h = self.size(g)
        L, R, T, B = 52, 22, 30, 26
        g.create_text(8, 10, text="Cumulative P&L", anchor="w", font=(self.app.font, 10, "bold"))
        items = [("total", "with rewards received", "#1a73e8"), ("trading", "trading only", "#f29900")]
        self.legend(g, "graph", items, w - R, 24, self.draw_graph)
        if not pts:
            g.create_text(w / 2, h / 2, text="no days yet", fill="#5f6368")
            return
        hidden = self.hidden.get("graph", set())
        show = [(2, "total"), (1, "trading")]
        show = [(i, k) for i, k in show if k not in hidden]
        vals = [0.0] + [p[i] for p in pts for i, _ in show]
        Y = self.axes(g, w, h, min(vals), max(vals), L, R, T + 8, B)
        n = len(pts)
        X = lambda i: L + (w - L - R) * (i / (n - 1) if n > 1 else 0.5)
        step = max(1, n // 5)
        for i, (d, _, _) in enumerate(pts):
            if (i % step == 0 and n - 1 - i > step / 2) or i == n - 1:
                g.create_text(X(i), h - B + 12, text=d[5:].replace("-", "/"), fill="#5f6368", font=(self.app.font, 8))
        colors = dict((k, col) for k, _, col in items)
        for idx, key in show:
            xy = [c for i, p in enumerate(pts) for c in (X(i), Y(p[idx]))]
            if n == 1:
                g.create_oval(xy[0] - 3, xy[1] - 3, xy[0] + 3, xy[1] + 3, fill=colors[key], outline=colors[key])
            else:
                g.create_line(*xy, fill=colors[key], width=2)

    def draw_rvf(self):
        """Per day of the month: rewards received (green) vs trading P&L (red), and the net (dot)."""
        c = self.rvf
        c.delete("all")
        w, h = self.size(c)
        L, R, T, B = 52, 12, 38, 26
        c.create_text(8, 10, text="Rewards vs fill losses by day", anchor="w", font=(self.app.font, 10, "bold"))
        items = [("rec", "rewards received", "#1e8e3e"), ("trd", "trading P&L", "#d93025"), ("net", "net", "#202124")]
        self.legend(c, "rvf", items, w - R, 24, self.draw_rvf)
        pts = rewards_vs_fills(self.day_rows, *self.month)
        if not pts:
            c.create_text(w / 2, h / 2, text="no days this month", fill="#5f6368")
            return
        hidden = self.hidden.get("rvf", set())
        vals = [0.0]
        for _, rec, trd, net in pts:
            vals += ([rec] if "rec" not in hidden else []) + ([trd] if "trd" not in hidden else []) \
                + ([net] if "net" not in hidden else [])
        Y = self.axes(c, w, h, min(vals), max(vals), L, R, T, B)
        n = len(pts)
        slot = (w - L - R) / n
        bw = max(2.0, min(14.0, slot * 0.38))
        step = max(1, n // 8)
        for i, (d, rec, trd, net) in enumerate(pts):
            x = L + slot * (i + 0.5)
            if "rec" not in hidden:
                c.create_rectangle(x - bw, Y(max(rec, 0)), x, Y(min(rec, 0)), fill="#1e8e3e", outline="")
            if "trd" not in hidden:
                c.create_rectangle(x, Y(max(trd, 0)), x + bw, Y(min(trd, 0)), fill="#d93025", outline="")
            if "net" not in hidden:
                c.create_oval(x - 3, Y(net) - 3, x + 3, Y(net) + 3, fill="#202124", outline="white")
            if (i % step == 0 and n - 1 - i > step / 2) or i == n - 1:
                c.create_text(x, h - B + 12, text=d[8:], fill="#5f6368", font=(self.app.font, 8))

    def market_rows(self):
        y, m = self.month
        calib = self.hist.get("calib")
        factor = calib[0] if calib else REWARD_FACTOR
        rew = market_rewards(self.hist.get("rewards_markets"), self.hist.get("est_markets"), factor, y, m)
        return market_pnl(self.hist.get("closed"), rew, y, m), factor

    def draw_markets(self):
        """P&L by market in the month: net = trading + rewards, the 15 best and 15 worst."""
        c = self.mkt
        c.delete("all")
        w, h = self.size(c)
        c.create_text(8, 10, text="P&L by market (month)", anchor="w", font=(self.app.font, 10, "bold"))
        items = [("trd", "trading", "#d93025"), ("rew", "rewards", "#1e8e3e")]
        self.legend(c, "mkt", items, w - 12, 24, self.draw_markets)
        rows, _ = self.market_rows()
        if not rows:
            c.create_text(w / 2, h / 2, text="no closed trades or rewards this month", fill="#5f6368")
            return
        hidden = self.hidden.get("mkt", set())
        net = lambda r: (r[1] if "trd" not in hidden else 0.0) + (r[2] if "rew" not in hidden else 0.0)
        rows = sorted(rows, key=net, reverse=True)
        T, B, L, R = 36, 14, 150, 60
        span = max([abs(net(r)) for r in rows] + [0.01])
        zero = L + (w - L - R) / 2
        X = lambda v: zero + (w - L - R) / 2 * v / span
        rh = (h - T - B) / len(rows)
        fs = 8 if rh >= 11 else 7
        c.create_line(zero, T - 2, zero, h - B, fill="#9aa0a6")
        for i, r in enumerate(rows):
            slug, trd, rew, est = r
            v = net(r)
            yy = T + rh * i
            label = slug if len(slug) <= 24 else slug[:23] + "…"
            c.create_text(L - 6, yy + rh / 2, text=label, anchor="e", fill="#3c4043", font=(self.app.font, fs))
            c.create_rectangle(min(zero, X(v)), yy + 1, max(zero, X(v)), yy + max(2, rh - 2),
                               fill="#1e8e3e" if v >= 0 else "#d93025", outline="")
            c.create_text(w - R + 4, yy + rh / 2, text=money(v, True) + (" est" if est and "rew" not in hidden else ""),
                          anchor="w", fill="#5f6368", font=(self.app.font, fs))
        c.create_text(8, h - 4, anchor="sw", fill="#9aa0a6", font=(self.app.font, 7),
                      text="rewards: Polymarket's per-market split; \"est\" = bot's calibrated estimate")

    def draw_scatter(self):
        """One dot per market: fills per hour quoted (x) vs rewards per hour quoted (y), dot size =
        hours quoted, green / red by its net in the month."""
        c = self.scat
        c.delete("all")
        w, h = self.size(c)
        c.create_text(8, 10, text="Fills vs rewards per hour quoted", anchor="w", font=(self.app.font, 10, "bold"))
        items = [("win", "net > 0", "#1e8e3e"), ("loss", "net < 0", "#d93025")]
        self.legend(c, "scat", items, w - 12, 24, self.draw_scatter)
        rows, factor = self.market_rows()
        pts = scatter_points(read_markets_daily(self.data_dir, *self.month), rows, factor) if self.data_dir else []
        hidden = self.hidden.get("scat", set())
        pts = [p for p in pts if ("win" if p[4] >= 0 else "loss") not in hidden]
        if not pts:
            c.create_text(w / 2, h / 2, text="no market data yet this month\n(collected from v1.57 on)",
                          fill="#5f6368", justify="center")
            return
        L, R, T, B = 52, 14, 36, 30
        xmax = max(p[1] for p in pts) * 1.1 or 1.0
        ymax = max(max(p[2] for p in pts) * 1.1, 0.01)
        Y = self.axes(c, w, h, 0.0, ymax, L, R, T, B, fmt=lambda v: f"${v:.2f}")
        X = lambda v: L + (w - L - R) * v / xmax
        for k in range(5):
            v = xmax * k / 4
            c.create_text(X(v), h - B + 10, text=f"{v:.1f}", fill="#5f6368", font=(self.app.font, 8))
        c.create_text((L + w - R) / 2, h - 6, text="fills per hour quoted", fill="#5f6368", font=(self.app.font, 8))
        hmax = max(p[3] for p in pts)
        for slug, fx, ry, hrs, net in sorted(pts, key=lambda p: -p[3]):
            r = 3 + 9 * (hrs / hmax) ** 0.5
            col = "#1e8e3e" if net >= 0 else "#d93025"
            dot = c.create_oval(X(fx) - r, Y(ry) - r, X(fx) + r, Y(ry) + r, fill=col, outline="white")
            tip = f"{slug}: {fx:.2f} fills/h, {money(ry)}/h rewards, {hrs:.1f} h, net {money(net, True)}"
            c.tag_bind(dot, "<Enter>", lambda e, t=tip: self.tip(c, t))
            c.tag_bind(dot, "<Leave>", lambda e: c.delete("tip"))

    def tip(self, c, text):
        c.delete("tip")
        w, _ = self.size(c)
        c.create_text(w - 12, 40, text=text, anchor="ne", fill="#202124", font=(self.app.font, 8), tags=("tip",),
                      width=w - 70)

    def draw_heat(self):
        """Hour of day x weekday (UTC-3) of the month's trades, by when our buy filled: colour = fill
        losses, number = trades."""
        c = self.heat
        c.delete("all")
        w, h = self.size(c)
        c.create_text(8, 10, text="Fill losses by hour (UTC-3)", anchor="w", font=(self.app.font, 10, "bold"))
        cells = heat_cells(self.hist.get("closed"), *self.month)
        L, T, R, B = 36, 30, 8, 22
        cw, ch = (w - L - R) / 24, (h - T - B) / 7
        worst = max([-v[0] for v in cells.values()] + [0.01])
        for di, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            c.create_text(L - 4, T + ch * (di + 0.5), text=name, anchor="e", fill="#5f6368", font=(self.app.font, 8))
            for hr in range(24):
                loss, n = cells.get((di, hr), (0.0, 0))
                x0, y0 = L + cw * hr, T + ch * di
                fill = pnl_color(loss, worst) if n else "#f8f9fa"
                c.create_rectangle(x0, y0, x0 + cw - 1, y0 + ch - 1, fill=fill, outline="")
                if n:
                    c.create_text(x0 + cw / 2, y0 + ch / 2, text=str(n), fill="#202124", font=(self.app.font, 7))
        for hr in range(0, 24, 3):
            c.create_text(L + cw * (hr + 0.5), h - B + 10, text=f"{hr:02d}", fill="#5f6368", font=(self.app.font, 8))
        tot = sum(v[0] for v in cells.values())
        c.create_text(w - 8, 10, anchor="e", fill="#5f6368", font=(self.app.font, 8),
                      text=f"{sum(v[1] for v in cells.values())} trades, losses {money(tot, True)}")

    def show_days(self, sess, received):
        rows = daily_rows(sess, received)
        self.day_rows = rows
        self.draw_charts()
        tot = {k: sum(r[k] for r in rows) for k in ("trading", "received", "total", "fills", "buys",
                                                    "transfers", "run_secs")}
        for r in rows + [dict(tot, day=f"Total · {len(rows)} day{'s' * (len(rows) != 1)}", end_equity=None)]:
            is_tot = r["day"].startswith("Total")
            self.dtree.insert("", "end", tags=("total",) if is_tot else
                              ("pos",) if r["total"] > 0.004 else ("neg",) if r["total"] < -0.004 else (),
                              values=(r["day"] if is_tot else fmt_day(r["day"]), money(r["trading"], True),
                                      money(r["received"]) if received is not None else "-",
                                      money(r["total"], True),
                                      human_duration(r["run_secs"]) if r.get("run_secs") else "-",
                                      f"{r['fills']} ({r['buys']})",
                                      money(r["transfers"], True) if abs(r["transfers"]) >= 0.01 else "-",
                                      money(r["end_equity"]) if r.get("end_equity") is not None else "-"))
        apply_sort(self.dtree)

    def show_transfers(self, sess):
        rows, put_in = transfer_rows(sess)
        for r in reversed(rows):                               # newest first
            tag = "gap" if r["type"] in ("between", "start") else "pos" if r["usdc"] > 0 else "neg"
            self.ttree.insert("", "end", tags=(tag,), values=(
                fmt_time(r["t"], "%d %b %Y %H:%M"),
                {"start": "Start", "deposit": "Deposit", "withdrawal": "Withdrawal",
                 "between": "Change between sessions"}[r["type"]],
                money(r["usdc"], r["type"] != "start"), money(r["net"]), r["what"]))
        now_eq = sess[-1].get("end_equity") or 0.0
        real = now_eq - put_in
        self.money_lbl.config(text=f"Put in {money(put_in)} (first start + deposits − withdrawals)  ·  "
                                   f"equity now {money(now_eq)}  ·  real result {money(real, True)} "
                                   f"(everything: trades, rewards received, open shares at mid; rewards earned but "
                                   f"not paid yet are not in it). Deposits never count as profit: they move "
                                   f"the P&L baseline.")

    @staticmethod
    def totals(sess):
        t = {k: sum(x.get(k) or 0 for x in sess)
             for k in ("secs", "pnl", "rewards", "total", "fills", "buys", "deposits")}
        days = {}
        for x in sess:                 # a day logged by two sessions counts once (its latest total)
            days.update(x.get("paid_days") or {})
        if days:
            t["rewards"] = sum(days.values())
            t["total"] = t["pnl"] + t["rewards"]
        # ROI on the money each session started with, weighted by how long it ran
        base = sum(x["start_equity"] * x["secs"] for x in sess) / t["secs"] if t["secs"] else 0
        secs_all = t["secs"]
        t.update(end_equity=sess[-1].get("end_equity", 0.0),
                 max_dd=max((x.get("max_dd", 0.0) for x in sess), default=0.0),
                 deployed=(sum(x.get("deployed", 0.0) * x["secs"] for x in sess) / secs_all
                           if secs_all else 0.0),
                 hedges=sum(x.get("hedges", 0) for x in sess), kills=sum(x.get("kills", 0) for x in sess),
                 markets=len(set().union(*(x.get("quoted") or set() for x in sess))))
        t.update(start=sess[0]["start"], mode="", start_equity=base,
                 rewards_kind="", roi=t["total"] / base if base > 0 else None,
                 per_h=t["total"] / (t["secs"] / 3600) if t["secs"] >= 180 else None,
                 won=sum(1 for x in sess if x["total"] > 0.004),
                 lost=sum(1 for x in sess if x["total"] < -0.004))
        return t

    @staticmethod
    def row(sm, label=None):
        rec = sm.get("received")
        dep = sm.get("deployed") or 0.0
        days = sm["secs"] / 86400
        got = rec if isinstance(rec, (int, float)) else sm["rewards"]
        rpd = got / dep / days if dep > 0 and sm["secs"] >= 600 else None
        buys = sm.get("buys") or 0
        return (label or fmt_time(sm["start"], "%d %b %Y %H:%M"),
                human_duration(sm["secs"]), money(sm["start_equity"]),
                money(sm["end_equity"]) if isinstance(sm.get("end_equity"), (int, float)) else "-",
                money(sm["deposits"], True) if abs(sm.get("deposits") or 0) >= 0.01 else "-",
                money(sm["pnl"], True),
                money(rec) if isinstance(rec, (int, float)) else "-",
                money(sm["total"], True),
                f"{sm['roi']:+.2%}" if sm.get("roi") is not None else "-",
                money(sm["per_h"], True) if sm.get("per_h") is not None else "-",
                money(-sm["max_dd"], True) if sm.get("max_dd") else "-",
                money(dep) if dep else "-",
                f"{rpd:.1%}" if rpd is not None else "-",
                money(sm["pnl"] / buys, True) if buys else "-",
                f"{sm['fills']} ({buys})",
                f"{sm.get('hedges', 0)} / {sm.get('kills', 0)}",
                str(sm.get("markets", 0)))


WATCH_DIR = os.path.join(BASE_DIR, "watch")


def watch_rows(variants):
    """The Watch window's table: (label, today's rules, strict rules) from watch/summary.json."""
    def cell(v, key, fmt, empty="-"):
        x = v.get(key)
        return fmt(x) if isinstance(x, (int, float)) else empty
    usd = lambda x: money(x, True)
    rows = [("Hours watched", "hours", lambda x: f"{x:.1f}", "-"),
            ("Market-hours with buys out", "quoted_h", lambda x: f"{x:.1f}", "-"),
            ("Estimated rewards", "rewards", usd, "-"),
            ("Buys that would have filled", "buys", str, "-"),
            ("Result of closed fills", "closed_pnl", usd, "-"),
            ("Shares still held, at today's price", "held_pnl", usd, "-"),
            ("Net", "net", usd, "-"),
            ("Net per market-hour", "net_per_h", lambda x: f"{'+' if x >= 0 else '-'}${abs(x):.3f}", "after 1 h"),
            ("Net per day", "net_per_day", usd, "after 24 h")]
    out = [(label, *(cell(v, key, fmt, empty) for v in variants)) for label, key, fmt, empty in rows]
    out.append(("In markets now", *(str(len(v.get("quoting") or [])) for v in variants)))
    return out


def watch_env(profile, bankroll, base=None):
    """The watch process's environment: the live tab's rules, a typed amount, never live. The wallet's keys
    are blanked (watch.py does the same before it reads .env)."""
    env = own_process_env(base)
    env.update(profile.settings())
    env.update(MODE="", DRY_RUN="true", BANKROLL=f"{bankroll:g}", WATCH_BANKROLL=f"{bankroll:g}", STOP_LOSS="",
               WATCH_DIR=WATCH_DIR, PYTHONUNBUFFERED="1", PRIVATE_KEY="", FUNDER_ADDRESS="", CLOB_API_KEY="",
               CLOB_SECRET="", CLOB_PASSPHRASE="")
    env.pop("RUN_FOR_S", None)
    return env


class WatchWindow:
    """v1.65: watch mode (rewards_bot/watch.py). Starts and stops it, and shows what today's rules and the
    strict ones would have earned. It runs apart from the live bot and never places an order."""

    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.proc = None
        self.asked_stop = 0.0
        self.started_at = 0.0
        self.win = win = tk.Toplevel(self.root)
        win.title("Watch mode - no orders")
        win.geometry("760x500")
        f = ttk.Frame(win, padding=(18, 14, 18, 14))
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Watch mode follows the real markets and pretends to quote. It never places an order and "
                          "doesn't use your wallet. A pretend buy fills when a real trade reaches its price. Rewards "
                          "are estimates. Let it run for 1 to 2 weeks before trusting the numbers.",
                  wraplength=715, justify="left", foreground=Panel.GREY).pack(anchor="w")
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=(12, 8))
        self.btn = ttk.Button(bar, text="Start watching", command=self.toggle)
        self.btn.pack(side="left")
        ttk.Label(bar, text="Pretend bankroll $").pack(side="left", padx=(16, 4))
        self.bank_var = tk.StringVar(value=f"{self.default_bankroll():g}")
        self.bank = ttk.Entry(bar, textvariable=self.bank_var, width=8)
        self.bank.pack(side="left")
        self.over_btn = ttk.Button(bar, text="Start over…", command=self.start_over)
        self.over_btn.pack(side="right")
        self.state_lbl = ttk.Label(f, text="", font=(app.font, 10, "bold"))
        self.state_lbl.pack(anchor="w", pady=(0, 6))
        self.table = ttk.Treeview(f, columns=("what", "today", "strict"), show="headings", height=10,
                                  selectmode="none")
        for col, text, width, anchor in (("what", "", 260, "w"), ("today", "Today's rules", 200, "e"),
                                         ("strict", "Strict: ROI 100%+, 72 h+ old", 230, "e")):
            self.table.heading(col, text=text, anchor=anchor)
            self.table.column(col, width=width, anchor=anchor)
        self.table.pack(fill="both", expand=True)
        self.refresh()

    # ----- state -----
    @staticmethod
    def summary():
        return read_json(os.path.join(WATCH_DIR, "summary.json"))

    def default_bankroll(self):
        """What it ran with last time, else the live bot's last bankroll, else $25."""
        live = read_json(self.app.panels[0].p.status_file) if self.app.panels else {}
        for v in (self.summary().get("bankroll"), live.get("bankroll")):
            if isinstance(v, (int, float)) and v >= 10:
                return round(v, 2)
        return 25.0

    def mode(self):
        """running / starting / stopping / stopped / died, from our process and summary.json."""
        s = self.summary()
        fresh = s.get("state") == "running" and time.time() - (s.get("updated") or 0) < 180 \
            and pid_alive(s.get("pid"))
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
        if fresh or self.proc is not None:
            if time.time() - self.asked_stop < 60:
                return "stopping"
            return "running" if fresh and (s.get("updated") or 0) >= self.started_at else "starting"
        return "died" if s.get("state") == "running" else "stopped"

    # ----- buttons -----
    def toggle(self):
        if self.mode() in ("running", "starting", "stopping"):
            touch(os.path.join(WATCH_DIR, "watch.stop"))
            self.asked_stop = time.time()
            self.refresh(again=False)
            return
        try:
            bank = float(self.bank_var.get().strip().lstrip("$").replace(",", "."))
            if not 10 <= bank <= 1_000_000:          # also refuses nan
                raise ValueError
        except ValueError:
            messagebox.showerror("Watch mode", "Pretend bankroll: type an amount of $10 or more.", parent=self.win)
            return
        self.start(bank)

    def start(self, bank):
        os.makedirs(WATCH_DIR, exist_ok=True)
        remove(os.path.join(WATCH_DIR, "watch.stop"))
        ensure_markets_file()
        args = [sys.executable, "--run-watch"] if FROZEN else [bot_python(), "-u", "-m", "rewards_bot.watch"]
        try:
            with open(os.path.join(WATCH_DIR, "watch.log"), "a", encoding="utf-8") as log:
                self.proc = subprocess.Popen(args, cwd=BASE_DIR, env=watch_env(self.app.panels[0].p, bank),
                                             stdout=subprocess.DEVNULL if FROZEN else log, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, close_fds=True)
        except OSError as e:
            messagebox.showerror("Could not start watch mode", repr(e), parent=self.win)
            return
        self.started_at, self.asked_stop = time.time(), 0.0
        self.refresh(again=False)

    def start_over(self):
        """New numbers from zero; the old ones are moved to watch/old-<time>, not deleted."""
        if self.mode() in ("running", "starting", "stopping"):
            return
        names = [n for n in ("today", "strict", "summary.json") if os.path.exists(os.path.join(WATCH_DIR, n))]
        if not names or not messagebox.askyesno(
                "Start over", "Set the numbers back to zero? The old files are kept in the watch folder.",
                parent=self.win):
            return
        dest = os.path.join(WATCH_DIR, f"old-{datetime.now():%Y%m%d-%H%M%S}")
        try:
            os.makedirs(dest)
            for n in names:
                os.replace(os.path.join(WATCH_DIR, n), os.path.join(dest, n))
        except OSError as e:
            messagebox.showerror("Start over", repr(e), parent=self.win)
        self.refresh(again=False)

    # ----- the picture -----
    def refresh(self, again=True):
        if not self.win.winfo_exists():
            return
        s, mode = self.summary(), self.mode()
        busy = mode in ("running", "starting", "stopping")
        text, color = {"running": ("Watching", Panel.GREEN), "starting": ("Starting…", Panel.GREY),
                       "stopping": ("Stopping…", Panel.GREY), "stopped": ("Not watching", Panel.GREY),
                       "died": ("Stopped unexpectedly: press Start watching to go on (watch\\watch.log)", Panel.RED),
                       }[mode]
        variants = s.get("variants") or []
        err = next((v["error"] for v in variants if v.get("error")), "")
        if mode == "running" and err:
            text, color = f"Watching, last cycle had an error: {err[:90]}", Panel.RED
        self.state_lbl.config(text=text, foreground=color)
        self.btn.config(text="Stop" if busy else "Start watching")
        self.btn.state(["disabled"] if mode == "stopping" else ["!disabled"])
        for w in (self.bank, self.over_btn):
            w.state(["disabled"] if busy else ["!disabled"])
        self.table.delete(*self.table.get_children())
        for row in watch_rows(variants if len(variants) == 2 else [{}, {}]):
            self.table.insert("", "end", values=row)
        if again:
            self.root.after(3000, self.refresh)


class App:
    """The window: one big tab per bot (PROFILES), each a full Panel, plus Update."""
    DOTS = {"running": "●", "paused": "❚❚", "starting": "●", "setup": "●", "stopping": "■",
            "external": "●", "stale": "?", "crashed": "✖", "stop_loss": "✖", "stop_exit": "✖",
            "stopped": ""}

    def __init__(self, root):
        self.root = root
        self.updating = False
        ver = ""
        if FROZEN:
            try:
                import updater
                ver = updater.running_version()
            except Exception:
                pass
        self.version = ver
        root.title("Polymarket Rewards Bot - Control Panel" + (f"  v{ver}" if ver else ""))
        root.geometry("1200x800")
        root.minsize(900, 600)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        style = ttk.Style()
        self.font = ("Segoe UI" if WINDOWS else "TkDefaultFont")
        style.configure("Big.TButton", font=(self.font, 12, "bold"), padding=(18, 10))
        style.configure("Bot.TNotebook.Tab", font=(self.font, 12, "bold"), padding=(22, 8))
        style.configure("Treeview", rowheight=24)

        bar = ttk.Frame(root, padding=(16, 10, 16, 0))
        bar.pack(fill="x")
        ttk.Label(bar, text="The live bot trades real money. Results adds up all its sessions.",
                  foreground=Panel.GREY).pack(side="left")
        self.update_btn = ttk.Button(bar, text="Update…", command=self.run_update)
        self.update_btn.pack(side="right")
        self.rules_btn = ttk.Button(bar, text="Rules", command=self.open_rules)
        self.rules_btn.pack(side="right", padx=(0, 8))
        self.watch_win = None
        self.watch_btn = ttk.Button(bar, text="Watch…", command=self.open_watch)
        self.watch_btn.pack(side="right", padx=(0, 8))
        # These act on the open bot tab.
        self.log_btn = ttk.Button(bar, text="Open log",
                                  command=lambda: self.on_panel(lambda p: p.open_file(p.p.log)))
        self.log_btn.pack(side="right", padx=(0, 16))
        self.folder_btn = ttk.Button(bar, text="Open folder",
                                     command=lambda: self.on_panel(lambda p: p.open_folder()))
        self.folder_btn.pack(side="right", padx=(0, 8))
        self.reset_btn = ttk.Button(bar, text="Reset session…",
                                    command=lambda: self.on_panel(lambda p: p.new_test()))
        self.reset_btn.pack(side="right", padx=(0, 8))
        self.panels = []

        # Shown only while a bot from a tab that no longer exists ($100 / $500, before v1.17)
        # is still running, so it can be stopped from here.
        self.old_bar = ttk.Frame(root, padding=(16, 6, 16, 0))
        self.old_lbl = ttk.Label(self.old_bar, text="", foreground="#b45309")
        self.old_lbl.pack(side="left")
        ttk.Button(self.old_bar, text="Stop them", command=self.stop_old_bots).pack(side="left",
                                                                                   padx=(10, 0))
        self.old_running = []
        self.root.after(2000, self.check_old_bots)

        self.tabs = ttk.Notebook(root, style="Bot.TNotebook", padding=(8, 6, 8, 0))
        self.tabs.pack(fill="both", expand=True)
        for prof in PROFILES:
            frame = ttk.Frame(self.tabs)
            self.tabs.add(frame, text=f"  {prof.title}  ")
            self.panels.append(Panel(self, frame, prof))
        frame = ttk.Frame(self.tabs)
        self.tabs.add(frame, text="  Results  ")
        self.results = ResultsTab(self, frame)
        self.tabs.bind("<<NotebookTabChanged>>", self.on_tab_changed)
        self.tray = None
        self.tray_q = queue.Queue()            # tray menu clicks (pystray's thread) -> Tk's thread
        self.tray_told = False
        self.set_window_icon()
        self.start_tray()

    # ----- v1.62: system-tray icon. Closing the window hides it there; the bots keep running. -----
    def set_window_icon(self):
        try:
            from PIL import ImageTk
            import app_icon
            self._icons = [ImageTk.PhotoImage(app_icon.image(n)) for n in (16, 32, 64)]
            self.root.iconphoto(True, *self._icons)
        except Exception:
            pass

    def start_tray(self):
        """The tray icon (Windows; pystray + Pillow). Without them the window closes as before."""
        try:
            import pystray
            import app_icon
        except Exception:
            return
        ask = self.tray_q.put
        menu = pystray.Menu(
            pystray.MenuItem("Open panel", lambda *_: ask("show"), default=True),
            pystray.MenuItem("Quit", lambda *_: ask("quit")))
        try:
            self.tray = pystray.Icon("PolyRewardsBot", app_icon.image(64), "Polymarket Rewards Bot", menu)
            self.tray.run_detached()
        except Exception as e:
            print("tray:", e)
            self.tray = None
            return
        self.root.after(200, self.poll_tray)

    def poll_tray(self):
        try:
            while True:
                what = self.tray_q.get_nowait()
                if what == "show":
                    self.show_window()
                elif what == "quit":
                    self.show_window()
                    self.quit_app()
        except queue.Empty:
            pass
        except tk.TclError:
            return                             # the window is gone
        if self.tray is not None:
            try:
                live = [p.p.title for p in self.panels if p.mode in ("running", "paused", "starting")]
                self.tray.title = ("Polymarket Rewards Bot: " + (" and ".join(live) + " running" if live
                                                                 else "no bot running"))[:120]
            except Exception:
                pass
            self.root.after(200, self.poll_tray)

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass

    def stop_tray(self):
        tray, self.tray = self.tray, None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass

    def destroy(self):
        self.stop_tray()
        self.root.destroy()

    def open_rules(self):
        p = self.current_panel() or (self.panels[0] if self.panels else None)
        if p is not None:
            p.open_rules()

    def open_watch(self):
        """v1.65: the Watch window (one at a time)."""
        if self.watch_win is not None and self.watch_win.win.winfo_exists():
            self.watch_win.win.deiconify()
            self.watch_win.win.lift()
            return
        self.watch_win = WatchWindow(self)

    def current_panel(self):
        try:
            i = self.tabs.index("current")
        except (AttributeError, tk.TclError):
            return None
        return self.panels[i] if i < len(self.panels) else None

    def on_panel(self, fn):
        p = self.current_panel()
        if p is not None:
            fn(p)

    def sync_tab_buttons(self):
        p = self.current_panel()
        for b in (self.log_btn, self.folder_btn):
            b.state(["!disabled"] if p is not None else ["disabled"])
        self.reset_btn.state(["!disabled"] if p is not None and getattr(p, "can_reset", False)
                             else ["disabled"])

    def on_tab_changed(self, _event=None):
        """Read the lifetime results when their tab is opened (at most every 10 s)."""
        self.sync_tab_buttons()
        try:
            if self.tabs.index("current") == len(self.panels) and time.time() - self.results.last > 10:
                self.results.refresh()
        except Exception as e:
            print("results:", e)

    def check_old_bots(self, again=True):
        """Look (in the background, every minute) for bots of removed tabs ($100 / $500, Paper)."""
        def work():
            found = []
            try:
                for _, args in find_bot_processes():
                    key = bot_key(args)
                    if in_this_folder(args) and any(p.key == key for p in OLD_PROFILES):
                        found.append(profile_by_key(key))
            except Exception:
                pass
            self.root.after(0, lambda: self._show_old_bots(found))
        threading.Thread(target=work, daemon=True).start()
        if again:
            self.root.after(60000, self.check_old_bots)

    def _show_old_bots(self, found):
        self.old_running = found
        if found:
            names = " and ".join(p.title for p in found)
            self.old_lbl.config(text=f"The old {names} bot (tab removed) is still running "
                                     "in the background. Its files stay where they are.")
            if not self.old_bar.winfo_ismapped():
                self.old_bar.pack(fill="x", before=self.tabs)
        elif self.old_bar.winfo_ismapped():
            self.old_bar.pack_forget()

    def stop_old_bots(self):
        """Ask the old bots to stop the same way their tab's Stop button did."""
        for p in self.old_running:
            touch(p.stop_file)
            remove(p.pause_file)
        self.old_lbl.config(text="Asked the old bots to stop; this note goes away once they have.")
        self.root.after(15000, lambda: self.check_old_bots(again=False))

    def show_tab_state(self, panel, mode):
        dot = self.DOTS.get(mode, "")
        word = {"external": "running", "stop_loss": "stop-loss", "stop_exit": "stop-loss, selling",
                "setup": "setting up"}.get(mode, mode)
        text = f"  {panel.p.title}   {dot} {word}  " if dot else f"  {panel.p.title}   stopped  "
        try:
            idx = self.panels.index(panel)
        except ValueError:
            return                                  # still being built
        if self.tabs.tab(idx, "text") != text:
            self.tabs.tab(idx, text=text)

    def any_running(self):
        return any(p.is_running() for p in self.panels)

    def run_update(self):
        """Download the latest code from GitHub and copy it here (see updater.py)."""
        if self.updating:
            return
        try:
            import updater
        except ImportError:
            messagebox.showerror("Updater missing", "updater.py was not found next to this panel.")
            return
        import tempfile
        self.updating = True
        self.update_btn.config(text="Checking…")
        self.update_btn.state(["disabled"])
        if FROZEN:
            self.run_exe_update(updater)
            return
        tmp = tempfile.mkdtemp(prefix="poly-update-")
        src = os.path.join(tmp, "repo")
        running = self.any_running()

        def work():
            try:
                sha = updater.fetch(src, log=lambda *_: None)
                res = (sha, updater.plan(src), None)
            except Exception as e:                   # UpdateError or anything unexpected
                res = (None, None, e)
            self.root.after(0, lambda: self._finish_update(updater, tmp, src, running, *res))

        threading.Thread(target=work, daemon=True).start()

    def _finish_update(self, updater, tmp, src, running, sha, changes, err):
        try:
            if err is not None:
                messagebox.showerror("Update failed", str(err))
                return
            if not changes:
                with open(updater.VERSION_FILE, "w", encoding="utf-8") as f:
                    f.write(sha)
                messagebox.showinfo("Up to date", f"You already have the latest version "
                                                  f"({sha[:7]}).")
                return
            listing = "\n".join(f"  {k:8} {r}" for r, k in changes[:25])
            if len(changes) > 25:
                listing += f"\n  ... and {len(changes) - 25} more"
            note = ("\n\nThe bot is running: it is not stopped, and it keeps its current code "
                    "until its next start. .bat files are left for later.") if running else ""
            if not messagebox.askyesno("Update available",
                                       f"Version {sha[:7]} changes these files:\n\n{listing}"
                                       f"\n\n.env, state\\ and logs are never touched; replaced "
                                       f"files are backed up in update_backup\\.{note}\n\n"
                                       "Install the update?"):
                return
            updated, skipped = updater.apply(src, changes, running, log=lambda *_: None)
            pip = None
            if "requirements.txt" in updated:
                pip = "skipped while the bot is running" if running else \
                    updater.install_requirements(log=lambda *_: None)
            if not skipped:
                with open(updater.VERSION_FILE, "w", encoding="utf-8") as f:
                    f.write(sha)
            text = updater.summary_text({"status": "updated", "sha": sha, "updated": updated,
                                         "skipped": skipped, "pip": pip})
            if "control_panel.py" in updated:
                if messagebox.askyesno("Update installed", text + "\n\nThe panel itself was "
                                       "updated. Reopen it now? (The bot keeps running.)"):
                    self.reopen()
                    return
            else:
                messagebox.showinfo("Update installed", text)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            self.updating = False
            self.update_btn.config(text="Update…")
            self.update_btn.state(["!disabled"])

    def run_exe_update(self, updater):
        """Exe version: download the newest PolyRewardsBot.exe built on GitHub and swap it in."""
        running = self.any_running()

        def done():
            self.updating = False
            self.update_btn.config(text="Update…")
            self.update_btn.state(["!disabled"])

        def check():
            try:
                res = (updater.latest_exe_release(), None)
            except Exception as e:
                res = (None, e)
            self.root.after(0, lambda: ask(*res))

        def ask(info, err):
            if isinstance(err, updater.AuthError):
                if self.ask_token(updater):
                    threading.Thread(target=check, daemon=True).start()
                    return
                return done()
            if err is not None:
                messagebox.showerror("Update failed", str(err))
                return done()
            mine = updater.running_version()
            if mine and updater.version_key(info["version"]) <= updater.version_key(mine):
                messagebox.showinfo("Up to date", f"You have the latest version (v{mine}).")
                return done()
            note = ("\n\nThe bot is running and keeps running on the current version until its "
                    "next start.") if running else ""
            if not messagebox.askyesno(
                    "Update available",
                    f"Version {info['version'] or '?'} is available (you have "
                    f"{'v' + mine if mine else 'an older build'}).\n\nDownload it and reopen the panel? "
                    f".env, state\\ and logs are not touched.{note}"):
                return done()
            self.update_btn.config(text="Downloading…")
            threading.Thread(target=lambda: fetch(info), daemon=True).start()

        def fetch(info):
            try:
                path = updater.download_exe(info, log=lambda *_: None)
                exe = updater.swap_exe(path)
                res = (exe, None)
            except Exception as e:
                res = (None, e)
            self.root.after(0, lambda: finish(*res))

        def finish(exe, err):
            if err is not None:
                messagebox.showerror("Update failed", str(err))
                return done()
            subprocess.Popen([exe], cwd=BASE_DIR, env=own_process_env(), close_fds=True)
            self.destroy()

        threading.Thread(target=check, daemon=True).start()

    def ask_token(self, updater):
        """One-time setup: ask for a read-only GitHub token and save it to .env. True if saved."""
        import webbrowser
        win = tk.Toplevel(self.root)
        win.title("Connect the updater to GitHub")
        win.transient(self.root)
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill="both", expand=True)
        steps = (
            "The bot's code is in a private GitHub repo, so Update needs a read-only key (a\n"
            "\"token\") once. It is saved in .env next to the exe and only used for updates.\n\n"
            "1.  Click \"Open GitHub token page\" and sign in if GitHub asks.\n"
            "2.  Repository access: choose \"Only select repositories\" and pick POLY-REWARDS-BOT.\n"
            "3.  Permissions > Repository permissions > Contents: Read-only\n"
            "     (it may already be set).\n"
            "4.  Click \"Generate token\", copy it (starts with github_pat_) and paste it below.")
        ttk.Label(frm, text=steps, justify="left").pack(anchor="w")
        ttk.Button(frm, text="Open GitHub token page",
                   command=lambda: webbrowser.open(updater.TOKEN_PAGE)).pack(anchor="w", pady=(10, 10))
        var = tk.StringVar()
        entry = ttk.Entry(frm, textvariable=var, show="•", width=60)
        entry.pack(fill="x")
        entry.focus_set()
        result = {"ok": False}

        def save():
            tok = var.get().strip()
            if not tok:
                return
            try:
                updater.save_token(tok)
            except OSError as e:
                messagebox.showerror("Could not save the token", repr(e), parent=win)
                return
            result["ok"] = True
            win.destroy()

        row = ttk.Frame(frm)
        row.pack(fill="x", pady=(12, 0))
        ttk.Button(row, text="Save and update", command=save).pack(side="right")
        ttk.Button(row, text="Cancel", command=win.destroy).pack(side="right", padx=(0, 8))
        entry.bind("<Return>", lambda _e: save())
        win.grab_set()
        self.root.wait_window(win)
        return result["ok"]

    def reopen(self):
        exe = sys.executable
        if WINDOWS:
            w = os.path.join(os.path.dirname(exe), "pythonw.exe")
            exe = w if os.path.exists(w) else exe
        subprocess.Popen([exe, os.path.join(BASE_DIR, "control_panel.py")], cwd=BASE_DIR,
                         creationflags=NO_WINDOW, close_fds=True)
        self.destroy()

    def on_close(self):
        """The window's X: with the tray icon, hide to the tray (the bots and the panel keep running;
        the tray menu's Quit really closes). Without it, ask as before."""
        if self.tray is not None:
            self.root.withdraw()
            if not self.tray_told:
                self.tray_told = True
                try:
                    self.tray.notify("Still running here. Click the icon to open the panel; "
                                     "right-click > Quit to close it.", "Polymarket Rewards Bot")
                except Exception:
                    pass
            return
        self.quit_app()

    def quit_app(self):
        running = [p for p in self.panels
                   if p.mode in ("running", "paused", "starting", "stale", "stopping")]
        if running:
            names = " and ".join(p.p.title for p in running)
            ans = messagebox.askyesnocancel(
                "Keep the bots running?",
                f"Still running: {names}.\n\n"
                "Yes  = close this window, keep the bots running in the background\n"
                "No   = stop them and close\n"
                "Cancel = go back")
            if ans is None:
                return
            if ans is False:
                for p in running:
                    p.stop()
        self.destroy()


def ensure_markets_file():
    """The exe carries a default markets.json; put it next to the exe if there is none yet."""
    dest = os.path.join(BASE_DIR, "markets.json")
    src = os.path.join(BUNDLE_DIR, "markets.json")
    if not os.path.exists(dest) and os.path.exists(src):
        shutil.copyfile(src, dest)


def fill_env(prof, env):
    """The panel already put this tab's settings (with the Bankroll / Stop-loss choice) in the
    bot's environment; only fill in what is missing, or the tab defaults would undo that choice
    (before v1.14 "Whole balance" ran as the $25 default)."""
    for k, v in prof.settings().items():
        env.setdefault(k, str(v))


def run_bot():
    """`PolyRewardsBot.exe --run-bot [--bot KEY]`: run one bot, logging to its state_console.log."""
    prof = profile_by_key(bot_key(" ".join(sys.argv[1:])))
    os.chdir(BASE_DIR)
    ensure_markets_file()
    fill_env(prof, os.environ)
    os.makedirs(prof.state_dir, exist_ok=True)
    log = open(prof.log, "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    from rewards_bot import bot as bot_mod
    bot_mod.main(["kill" if os.environ.get("KILL_SWITCH") == "1" else "run"])


def run_watch():
    """`PolyRewardsBot.exe --run-watch`: watch mode, logging to watch/watch.log."""
    os.chdir(BASE_DIR)
    ensure_markets_file()
    os.makedirs(WATCH_DIR, exist_ok=True)
    os.environ.setdefault("WATCH_DIR", WATCH_DIR)
    sys.stdout = sys.stderr = open(os.path.join(WATCH_DIR, "watch.log"), "a", encoding="utf-8", buffering=1)
    from rewards_bot import watch
    watch.main()


def selftest():
    """`--selftest`: check the exe can import everything the bot loads lazily (used by the build)."""
    import importlib
    import traceback
    out = os.path.join(BASE_DIR, "selftest.txt")
    try:
        for mod in ("requests", "dotenv", "rewards_bot.bot", "rewards_bot.wallet", "rewards_bot.watch",
                    "updater", "eth_abi", "eth_account", "app_icon", "pystray", "PIL.ImageTk",
                    "py_clob_client_v2"):
            importlib.import_module(mod)
        from py_clob_client_v2 import (ApiCreds, AssetType, BalanceAllowanceParams,  # noqa
                                       ClobClient, OpenOrderParams, OrderArgs, OrderType)
        result = "ok"
    except Exception:
        result = traceback.format_exc()
    with open(out, "w", encoding="utf-8") as f:
        f.write(result)


def main():
    if "--run-bot" in sys.argv[1:]:
        run_bot()
        return
    if "--run-watch" in sys.argv[1:]:
        run_watch()
        return
    if "--selftest" in sys.argv[1:]:
        selftest()
        return
    if FROZEN:
        try:
            import updater
            updater.cleanup_old_exes()
        except Exception:
            pass
    if WINDOWS:
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)   # crisp text on HiDPI screens
        except Exception:
            pass
        try:   # v1.62: the taskbar shows our icon, not Python's (when run from source with pythonw)
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PolyRewardsBot.Panel")
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
