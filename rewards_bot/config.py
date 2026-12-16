"""Settings from .env and markets.json."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # optional
    load_dotenv = None


def _fast(v: float) -> float:
    """FAST_CHECK_S: 0 is off; otherwise at least 0.25 s. The check reads all our books in one
    request (Polymarket allows 500 of those per 10 s; 0.25 s is 40)."""
    return 0.0 if v <= 0 else max(0.25, v)


def stop_loss_usd(spec, bankroll: float) -> float:
    """The stop-loss in dollars from what was typed: "10%" is a share of the bankroll, "3" or
    "$3" is a fixed amount. Empty means the default 10%. ValueError if it is not a number."""
    txt = str(spec or "").strip().replace("$", "").replace(",", ".").replace(" ", "")
    if not txt:
        return round(0.10 * bankroll, 2)
    if txt.endswith("%"):
        return round(float(txt[:-1]) / 100 * bankroll, 2)
    return round(float(txt), 2)


def position_stop_price(spec, entry: float) -> float | None:
    """The price at which one held position is sold at market, from what was typed: "off" or
    empty = never, "5c" = 5 cents under the average buy price, "30%" = 30% under it.
    ValueError if it is not one of those."""
    txt = str(spec or "").strip().lower().replace(",", ".").replace(" ", "")
    if txt in ("", "off", "none", "no", "0", "0c", "0%"):
        return None
    if txt.endswith("%"):
        pct = float(txt[:-1])
        if not 0 < pct < 100:
            raise ValueError("percent must be between 0 and 100")
        return entry * (1 - pct / 100)
    if txt.endswith("c"):
        cents = float(txt[:-1])
    else:
        v = float(txt.lstrip("$"))
        cents = v * 100 if v < 1 else v        # "0.05" = 5c, "5" = 5c
    if not 0 < cents < 100:
        raise ValueError("cents must be between 0 and 100")
    return entry - cents / 100


def live_sizing(bankroll: float, markets: int = 4, stop_loss="10%") -> dict:
    """Settings that scale with the money the live bot may use: keep ~4% (at least $1) back,
    split the rest evenly over `markets`, and stop at -10% (or the typed stop-loss).
    $25 -> $1 reserve, 4 x $6, -$2.50."""
    reserve = round(max(1.0, 0.04 * bankroll), 2)
    return {"bankroll": round(bankroll, 2), "reserve": reserve, "max_markets": markets,
            "max_market_usd": round(max(0.0, bankroll - reserve) / markets, 2),
            "max_loss": stop_loss_usd(stop_loss, bankroll)}


def _f(name: str, default: float) -> float:
    v = os.getenv(name)
    return float(v) if v not in (None, "") else default


@dataclass
class Config:
    dry_run: bool = True
    private_key: str = ""
    funder: str = ""                # Polymarket proxy wallet address (shown in your profile)
    signature_type: int = 1         # 0 = EOA, 1 = email/Magic proxy, 2 = browser-wallet proxy
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""

    bankroll: float = 100.0         # total $ this bot may use
    bankroll_all: bool = False      # BANKROLL=all: live, use the whole account balance (sized at start)
    kill: bool = False              # the panel's Kill switch: sell everything, then exit
    stop_loss: str = ""             # with BANKROLL=all: "10%" of the balance or a dollar amount
    min_book_depth: float = 250.0   # scanner skips books with less than this ($) within 5c of the mid
    min_volume_24h: float = 0.0     # ...and markets trading less than this ($/day); 0 = off
    max_volume_24h: float = 5000.0  # ...and markets trading more than this ($/day): they fill us most; 0 = off
    max_swing_1h: float = 0.20      # pause a market while its price range over the last hour is above this; 0 = off
    pump_pct: float = 0.30          # pause a market while a token is this far (and 3c+) over its 1 h low; 0 = off
    min_day_roi: float = 0.25       # ...and markets whose est. $/day is under this share of the order cost; 0 = off
    block_events: bool = True       # skip esports / sports matches and short events (EVENT_TERMS)
    event_terms: str = ""           # ";;"-separated regexes; "" = the built-in list in scanner.py
    block_avoid: bool = True        # skip weather / sports lines / short-term crypto / one-day markets
    avoid_terms: str = ""           # ";;"-separated regexes; "" = the built-in list in scanner.py
    max_market_share: float = 0.40  # no market gets more than this share of the bankroll
    hedge_cooldown_s: float = 1800.0   # after a hedge: no new buys in that market for this long
    pos_stop_pause_s: float = 1800.0   # after a position stop: the same
    tick_log: bool = True           # log every trade / best-price change of our markets (state/ticks/)
    hold_drop_pct: float = 0.20     # big-drop hold: at hedge time a bid this far under entry is not sold at market...
    hold_max_s: float = 21600.0     # ...until the shares have been held this long (0.20 / 6 h; HOLD_DROP_PCT=0 = off)
    hedge_after_s: float = 3600.0   # after a fill: sell at entry + 1c for this long, then at market (0 = off)
                                    # v1.63: was 3 min; live fills dip -4c at 1 min and are back to +0.9c at 6 h
    passive_exit_s: float = 1800.0  # v1.63: when the hedge / big-drop hold time runs out, first rest the sell
                                    # at the best ask (no entry floor) this long, then sell at market (0 = off)
    hedge_max_slip: float = 0.02    # a hedge sell never goes more than this under the best bid (FAK limit)
    size_by_pool: bool = True       # split the money over markets by reward pool, bigger orders in better pools
    blocked: frozenset = frozenset()  # slugs / condition ids blocked by hand (live\\blocked_markets.json)
    position_stop: str = ""         # sell one position at market this far under its entry ("5c", "30%"); "" = off
    reserve: float = 15.0           # $ never committed to orders
    balance_every_s: float = 60.0    # BANKROLL=all: re-read the account balance this often while running
    max_loss: float = 10.0          # stop everything when equity falls this far below the start
    max_market_usd: float = 50.0    # cap on buy orders per market
    back_ticks: int = 0             # load() / the panel default to 1 tick since v1.61
    fill_risk: bool = False         # v1.61: per-bid fill-risk rule (last hour of sells vs queue in front); on in load()
    fill_risk_window_s: float = 3600.0
    size_mult: float = 1.0
    min_daily_rate: float = 10.0    # skip a market whose reward pool falls below this
    min_hours_to_end: float = 48.0  # stop quoting this long before a market's end date
    jump_threshold: float = 0.03
    jump_window_s: float = 60.0
    jump_cooldown_s: float = 600.0
    loop_s: float = 5.0             # main cycle: positions, orders, hedge timer, stops (v1.52: was 20 s)
    fast_check_s: float = 2.0       # between cycles, re-check prices this often and pull quotes on a jump (0 = off)
    stream: bool = True             # follow Polymarket's websocket feeds (book moves, our fills)
    stream_requote_s: float = 1.0   # re-quote at most this often when the feed shows the mid moved
    order_ttl_s: float = 300.0      # GTD orders expire on their own this long after posting (0 = GTC)
    run_for_s: float = 0.0          # stop by itself after this many seconds (0 = run until stopped)

    # Market scanner (AUTO_MARKETS=true): pick the markets to quote instead of using markets.json.
    auto_markets: bool = True
    pick_hold_min: float = 10.0     # v1.56: a new pick is kept at least this long while it passes the filters
    scan_every_min: float = 1.0     # rescan this often (v1.52: was 20; a scan takes ~5 s, runs in the background)
    max_markets: int = 4            # quote at most this many markets at once
    scan_min_days_to_end: float = 3.0
    scan_max_day_move: float = 0.10  # skip markets whose price moved more than this in the last day
    scan_pages: int = 20            # at most this many pages of 500 (highest pool first); stops below MIN_DAILY_RATE
    scan_max_spread: float = 0.03   # skip books wider than this (empty books: our share estimate is guesswork)
    scan_max_share: float = 0.50    # rank markets as if our share were at most this
    max_buy_price: float = 0.90     # never buy a token priced above this (those fills lost the most)
    min_buy_price: float = 0.0      # never buy a token priced below this (0 = off)
    exit_depth_mult: float = 0.0    # buy only if bids within 2c on the token are >= this x the order (0 = off)
    region_check_min: float = 30.0  # live: re-check Polymarket's location rules this often
    min_age_h: float = 12.0         # skip markets created less than this many hours ago (0 = off)
    score_by_loss: bool = True      # rank markets by 0.8 x est. $/day - expected fill loss/day, skip when <= 0
    fill_ratio: float = 0.25        # ...share of a market's taker sells (5+ shares) that fill us
    loss_per_share: float = 0.03    # ...and what each such fill loses per share of our order
    exit_edge: float = 0.01         # sell held shares at no less than their average buy price + this

    markets: list[dict] = field(default_factory=list)
    state_dir: Path = Path("state")


def _on(v: str) -> bool:
    return str(v).strip().lower() not in ("0", "false", "no", "off")


# v1.62: the panel's Rules window, applied to a running bot (state/live_rules.json): env name ->
# (Config field, how load() reads it). Keep in step with load() and control_panel.RULES.
RULE_FIELDS = {
    "BLOCK_EVENTS": ("block_events", _on), "EVENT_TERMS": ("event_terms", lambda v: str(v).strip()),
    "BLOCK_AVOID": ("block_avoid", _on), "AVOID_TERMS": ("avoid_terms", lambda v: str(v).strip()),
    "MIN_DAY_ROI": ("min_day_roi", float), "MAX_VOLUME_24H": ("max_volume_24h", float),
    "MIN_AGE_H": ("min_age_h", float), "SCORE_BY_LOSS": ("score_by_loss", _on),
    "FILL_RATIO": ("fill_ratio", float), "LOSS_PER_SHARE": ("loss_per_share", float),
    "MIN_VOLUME_24H": ("min_volume_24h", float), "MIN_BOOK_DEPTH": ("min_book_depth", float),
    "MIN_DAILY_RATE": ("min_daily_rate", float), "SCAN_MAX_SPREAD": ("scan_max_spread", float),
    "SCAN_MIN_DAYS_TO_END": ("scan_min_days_to_end", float),
    "SCAN_MAX_DAY_MOVE": ("scan_max_day_move", float), "MAX_SWING_1H": ("max_swing_1h", float),
    "PUMP_PCT": ("pump_pct", float), "SCAN_EVERY_MIN": ("scan_every_min", float),
    "PICK_HOLD_MIN": ("pick_hold_min", float), "LOOP_S": ("loop_s", float),
    "MAX_MARKET_SHARE": ("max_market_share", float), "MAX_BUY_PRICE": ("max_buy_price", float),
    "EXIT_DEPTH_MULT": ("exit_depth_mult", float), "MIN_BUY_PRICE": ("min_buy_price", float),
    "EXIT_EDGE": ("exit_edge", float), "JUMP_THRESHOLD": ("jump_threshold", float),
    "JUMP_WINDOW_S": ("jump_window_s", float), "JUMP_COOLDOWN_S": ("jump_cooldown_s", float),
    "HOLD_DROP_PCT": ("hold_drop_pct", float), "HOLD_MAX_H": ("hold_max_s", lambda v: float(v) * 3600),
    "HEDGE_MAX_SLIP": ("hedge_max_slip", float),
    "PASSIVE_EXIT_MIN": ("passive_exit_s", lambda v: float(v) * 60),
    "HEDGE_COOLDOWN_MIN": ("hedge_cooldown_s", lambda v: float(v) * 60),
    "POS_STOP_PAUSE_MIN": ("pos_stop_pause_s", lambda v: float(v) * 60),
    "MIN_HOURS_TO_END": ("min_hours_to_end", float), "ORDER_TTL_S": ("order_ttl_s", float),
    "FAST_CHECK_S": ("fast_check_s", lambda v: _fast(float(v))), "FILL_RISK": ("fill_risk", _on),
    "FILL_RISK_MIN": ("fill_risk_window_s", lambda v: float(v) * 60),
    "STREAM": ("stream", lambda v: str(v).lower() != "false"), "TICK_LOG": ("tick_log", _on),
}


def rule_values(env: dict) -> dict:
    """Config field -> value for the rules in `env` (names RULE_FIELDS doesn't know are left out).
    ValueError if a number isn't one."""
    out = {}
    for name, raw in env.items():
        if name not in RULE_FIELDS or raw is None:
            continue
        field_name, parse = RULE_FIELDS[name]
        if str(raw).strip() == "" and field_name not in ("event_terms", "avoid_terms"):
            continue                           # nothing typed: keep what the bot has ("" terms = built-in list)
        try:
            v = parse(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{name}={raw!r} is not a number")
        if isinstance(v, float) and v < 0:
            raise ValueError(f"{name} can't be negative")
        out[field_name] = v
    return out


def load(markets_path: str = "markets.json") -> Config:
    if load_dotenv:
        load_dotenv()
    c = Config(
        dry_run=os.getenv("DRY_RUN", "true").lower() != "false" or os.getenv("MODE", "").lower() == "paper",
        private_key=os.getenv("PRIVATE_KEY", ""),
        funder=os.getenv("FUNDER_ADDRESS", ""),
        signature_type=int(os.getenv("SIGNATURE_TYPE", "1")),
        api_key=os.getenv("CLOB_API_KEY", ""),
        api_secret=os.getenv("CLOB_SECRET", ""),
        api_passphrase=os.getenv("CLOB_PASSPHRASE", ""),
        bankroll_all=os.getenv("BANKROLL", "").strip().lower() == "all",
        bankroll=0.0 if os.getenv("BANKROLL", "").strip().lower() == "all" else _f("BANKROLL", 100.0),
        stop_loss=os.getenv("STOP_LOSS", "").strip(),
        position_stop=os.getenv("POSITION_STOP", "").strip(),
        min_book_depth=_f("MIN_BOOK_DEPTH", 250.0),
        min_volume_24h=_f("MIN_VOLUME_24H", 0.0),
        max_volume_24h=_f("MAX_VOLUME_24H", 5000.0),
        min_day_roi=_f("MIN_DAY_ROI", 0.25),
        max_swing_1h=_f("MAX_SWING_1H", 0.20),
        pump_pct=_f("PUMP_PCT", 0.30),
        block_events=os.getenv("BLOCK_EVENTS", "true").strip().lower() not in ("0", "false", "no", "off"),
        event_terms=os.getenv("EVENT_TERMS", "").strip(),
        block_avoid=os.getenv("BLOCK_AVOID", "true").strip().lower() not in ("0", "false", "no", "off"),
        avoid_terms=os.getenv("AVOID_TERMS", "").strip(),
        max_market_share=_f("MAX_MARKET_SHARE", 0.40),
        hedge_cooldown_s=_f("HEDGE_COOLDOWN_MIN", 30.0) * 60,
        pos_stop_pause_s=_f("POS_STOP_PAUSE_MIN", 30.0) * 60,
        hedge_after_s=_f("HEDGE_AFTER_MIN", 60.0) * 60,
        passive_exit_s=_f("PASSIVE_EXIT_MIN", 30.0) * 60,
        hedge_max_slip=_f("HEDGE_MAX_SLIP", 0.02),
        hold_drop_pct=_f("HOLD_DROP_PCT", 0.20),
        tick_log=os.getenv("TICK_LOG", "true").strip().lower() not in ("0", "false", "no", "off"),
        hold_max_s=_f("HOLD_MAX_H", 6.0) * 3600,
        size_by_pool=os.getenv("SIZE_BY_POOL", "true").strip().lower() not in ("0", "false", "no", "off"),
        reserve=_f("RESERVE", 15.0),
        balance_every_s=_f("BALANCE_EVERY_MIN", 1.0) * 60,
        max_loss=_f("MAX_LOSS", 10.0),
        max_market_usd=_f("MAX_MARKET_USD", 50.0),
        back_ticks=int(_f("BACK_TICKS", 1)),
        fill_risk=os.getenv("FILL_RISK", "true").strip().lower() not in ("0", "false", "no", "off"),
        fill_risk_window_s=_f("FILL_RISK_MIN", 60) * 60,
        size_mult=_f("SIZE_MULT", 1.0),
        min_daily_rate=_f("MIN_DAILY_RATE", 10.0),
        min_hours_to_end=_f("MIN_HOURS_TO_END", 48.0),
        jump_threshold=_f("JUMP_THRESHOLD", 0.03),
        jump_window_s=_f("JUMP_WINDOW_S", 60.0),
        jump_cooldown_s=_f("JUMP_COOLDOWN_S", 600.0),
        loop_s=_f("LOOP_S", 5.0),
        fast_check_s=_fast(_f("FAST_CHECK_S", 2.0)),
        stream=os.getenv("STREAM", "true").lower() != "false",
        stream_requote_s=_f("STREAM_REQUOTE_S", 1.0),
        order_ttl_s=_f("ORDER_TTL_S", 300.0),
        run_for_s=_f("RUN_FOR_S", 0.0),
        auto_markets=os.getenv("AUTO_MARKETS", "true").lower() != "false",
        scan_every_min=_f("SCAN_EVERY_MIN", 1.0),
        pick_hold_min=_f("PICK_HOLD_MIN", 10.0),
        max_markets=int(_f("MAX_MARKETS", 4)),
        scan_min_days_to_end=_f("SCAN_MIN_DAYS_TO_END", 3.0),
        scan_max_day_move=_f("SCAN_MAX_DAY_MOVE", 0.10),
        scan_pages=int(_f("SCAN_PAGES", 20)),
        scan_max_spread=_f("SCAN_MAX_SPREAD", 0.03),
        scan_max_share=_f("SCAN_MAX_SHARE", 0.50),
        max_buy_price=_f("MAX_BUY_PRICE", 0.90),
        min_buy_price=_f("MIN_BUY_PRICE", 0.0),
        exit_depth_mult=_f("EXIT_DEPTH_MULT", 0.0),
        exit_edge=_f("EXIT_EDGE", 0.01),
        min_age_h=_f("MIN_AGE_H", 12.0),
        score_by_loss=os.getenv("SCORE_BY_LOSS", "true").strip().lower() not in ("0", "false", "no", "off"),
        fill_ratio=_f("FILL_RATIO", 0.25),
        loss_per_share=_f("LOSS_PER_SHARE", 0.03),
        region_check_min=_f("REGION_CHECK_MIN", 30.0),
        state_dir=Path(os.getenv("STATE_DIR", "state")),
    )
    c.markets = [m for m in json.loads(Path(markets_path).read_text())["markets"] if m.get("enabled", True)]
    if c.bankroll_all and c.dry_run:
        raise SystemExit("BANKROLL=all (whole balance) only works in live mode; give an amount for "
                         "dry runs.")
    try:
        stop_loss_usd(c.stop_loss, 100.0)
    except ValueError:
        raise SystemExit(f"STOP_LOSS={c.stop_loss!r} is not a number: use e.g. 10% or 3 (dollars).")
    try:
        position_stop_price(c.position_stop, 0.5)
    except ValueError:
        raise SystemExit(f"POSITION_STOP={c.position_stop!r}: use off, cents like 5c, or a percent like 30%.")
    if not c.dry_run:
        missing = [n for n, v in (("PRIVATE_KEY", c.private_key), ("FUNDER_ADDRESS", c.funder)) if not v]
        if missing:
            raise SystemExit(f"Live mode needs {', '.join(missing)} in .env")
    return c
