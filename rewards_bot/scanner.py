"""Market scanner: finds the rewarded Polymarket markets worth quoting with our bankroll.

Every SCAN_EVERY_MIN minutes the bot calls `scan()`. It
  1. pulls the rewarded markets (highest reward pool first),
  2. drops the ones we can't or shouldn't quote: pool below MIN_DAILY_RATE, a two-sided quote at the
     reward minimum size costs more than MAX_MARKET_USD, ending within SCAN_MIN_DAYS_TO_END days,
     price near 0 or 1, moved more than SCAN_MAX_DAY_MOVE in the last day, or a weather / sports /
     short-term crypto market, or a one-day event ("... on December 7"): research on Dec 1 found
     those swing between zero and 40%+ share within an hour and makers lost 1-10% on fills,
  3. reads each remaining order book, skips books wider than SCAN_MAX_SPREAD (3c), and estimates our
     share of the pool and $/day for a quote at the minimum size (same formula the bot uses while
     quoting), counting the share as at most SCAN_MAX_SHARE (50%),
  4. picks the best $/day markets until MAX_MARKETS or the bankroll (BANKROLL - RESERVE) is used up,
     skipping any whose price ranged more than MAX_SWING_1H in the last hour (swing pause).

The result is written to state/scanner.json for the control panel.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import polymarket as pm
from .strategy import Book, QuoteSettings, RewardParams, desired_quotes, estimate_share, our_q, sides_info, fit_exit_depth

# Markets the research says to avoid: fast, news/tick-driven prices that pick off resting quotes.
# Each entry is one regular expression (case-insensitive); the panel's Rules tab can edit both lists
# (AVOID_TERMS / EVENT_TERMS, entries separated by ";;").
AVOID_TERMS = [
    r"temperature", r"weather", r"rain", r"snow", r"hurricane",                         # weather
    r"up[- ]or[- ]down", r"price[- ]of[- ](bitcoin|btc|eth|sol|xrp)",                    # short-term crypto
    r"\bvs\.?\b", r"\bo/u\b", r"over/under", r"spread", r"moneyline",                    # sports lines
    r"\b(nba|nfl|nhl|mlb|ncaa|ufc|atp|wta|epl|premier[- ]league|champions[- ]league)\b",
    r"\b(win|beat|score)\b.*\b(on|tonight|game|match)\b",
    # "... on December 7": one-day event markets jump to 0 or 1 during that day
    r"\bon[- ](jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(tember)?|"
    r"oct(ober)?|nov(ember)?|dec(ember)?)[- ]\d{1,2}\b",
]

# Short-lived event markets: esports / sports matches, stages and tournaments, results like "3-0",
# and "today / tonight / this weekend". A G2 "go 3-0 in stage 3 of the PGL Major" market resolved
# to 0 within hours on Dec 3 and cost $4.60, 53% of that day's trading loss.
EVENT_TERMS = [
    r"\b\d-\d\b", r"\bstage[- ]\d", r"\bround[- ]of[- ]\d+", r"\bmatchday", r"\bweek[- ]\d+\b",
    r"\bgame[- ]\d\b", r"\bmap[- ]\d\b", r"grand[- ]final", r"play-?offs?", r"\bgroup[- ]stage",
    r"quarter-?finals?", r"semi-?finals?",
    r"\b(pgl|iem|esl|blast|cs2|csgo|counter[- ]strike|dota|valorant|league[- ]of[- ]legends|lol[- ]worlds|"
    r"overwatch|rocket[- ]league|esports?)\b",
    r"\b(la[- ]liga|serie[- ]a|bundesliga|ligue[- ]1|mls|formula[- ]1|f1|grand[- ]prix|wimbledon|"
    r"us[- ]open|french[- ]open|australian[- ]open|olympics?|world[- ]cup|super[- ]bowl|stanley[- ]cup|"
    r"world[- ]series|fifa|uefa|boxing|fight)\b",
    r"\b(today|tonight|this[- ]week(end)?)\b",
]
TERM_SEP = ";;"
_COMPILED: dict[str, re.Pattern | None] = {}


def terms_regex(text: str | None, default: list[str]) -> re.Pattern | None:
    """One regex from a ";;"-separated list ("" = the built-in list). Entries that are not valid
    regular expressions are matched as plain text. None for an empty list."""
    key = text if text else TERM_SEP.join(default)
    if key not in _COMPILED:
        parts = []
        for t in (x.strip() for x in key.split(TERM_SEP)):
            if not t:
                continue
            try:
                re.compile(t)
                parts.append(f"(?:{t})")
            except re.error:
                parts.append(re.escape(t))
        _COMPILED[key] = re.compile("|".join(parts), re.IGNORECASE) if parts else None
    return _COMPILED[key]


AVOID = terms_regex("", AVOID_TERMS)
EVENTS = terms_regex("", EVENT_TERMS)
SHORT_EVENT = "sports / esports match or short event"


def _rate(m: dict) -> float:
    return sum(float(c.get("rate_per_day") or 0) for c in m.get("rewards_config") or [])


def _end(m: dict) -> dt.datetime | None:
    raw = (m.get("end_date") or "").strip()
    if not raw:
        return None
    try:
        d = dt.datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        try:
            return dt.datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            return None


def min_cost(m: dict) -> float:
    """Dollars for the smallest order that earns rewards: the minimum shares on the cheaper side."""
    try:
        price = float((m.get("tokens") or [{}])[0].get("price") or 0)
        return float(m.get("rewards_min_size") or 0) * min(price, 1 - price)
    except (TypeError, ValueError, IndexError):
        return 0.0


TOO_BIG = "minimum size too big for our budget"


def prefilter(m: dict, cfg, now: dt.datetime) -> str | None:
    """Reason to drop a market before reading its book, or None to keep it."""
    blocked = getattr(cfg, "blocked", None)
    if blocked and (m.get("market_slug") in blocked or m.get("condition_id") in blocked):
        return "blocked by hand"
    rate = _rate(m)
    if rate < cfg.min_daily_rate:
        return "pool too small"
    text = f"{m.get('question', '')} {m.get('market_slug', '')} {m.get('event_slug', '')}"
    avoid = terms_regex(getattr(cfg, "avoid_terms", ""), AVOID_TERMS) if getattr(cfg, "block_avoid", True) else None
    if avoid is not None and avoid.search(text):
        return "weather / sports / short-term"
    events = terms_regex(getattr(cfg, "event_terms", ""), EVENT_TERMS) if getattr(cfg, "block_events", True) else None
    if events is not None and events.search(text):
        return SHORT_EVENT
    toks = m.get("tokens") or []
    if len(toks) != 2:
        return "not a yes/no market"
    try:
        min_size = float(m.get("rewards_min_size") or 0)
        price = float(toks[0].get("price") or 0)
    except (TypeError, ValueError):
        return "bad data"
    if not (0.04 <= price <= 0.96):
        return "price near 0 or 1"
    if min_size * min(price, 1 - price) > cfg.max_market_usd:   # even the cheaper side won't fit
        return TOO_BIG
    if abs(float(m.get("one_day_price_change") or 0)) > cfg.scan_max_day_move:
        return "moved too much in the last day"
    end = _end(m)
    if end is not None and end < now:
        end = None                                    # stale end date in the rewards feed; check later
    if end is not None and (end - now).total_seconds() < cfg.scan_min_days_to_end * 86400:
        return "ends too soon"
    return None


def _prefilter_except_size(m: dict, cfg, now) -> str | None:
    """prefilter() with the budget check switched off."""
    return prefilter(m, _with_budget(cfg, float("inf")), now)


def _with_budget(cfg, per_market: float):
    import copy
    c = copy.copy(cfg)
    c.max_market_usd = per_market
    return c


def book_depth(book: Book, within: float = 0.05) -> float:
    """Dollars resting within `within` of the mid on both sides (asks valued as the No they are)."""
    mid = book.mid
    if mid is None:
        return 0.0
    return sum(p * s for p, s in book.bids if mid - p <= within + 1e-9) + \
        sum((1 - p) * s for p, s in book.asks if p - mid <= within + 1e-9)


def thin(r: dict, cfg) -> str | None:
    """Why a candidate's book is too thin to quote (exits there cost too much), or None."""
    if r.get("exit_ok") is False:
        return f"thin exit ({r.get('exit_note', '')})"
    if r.get("depth", 0) < cfg.min_book_depth:
        return f"thin book (${r.get('depth', 0):.0f} near the mid)"
    if r.get("volume_24h", 0) < cfg.min_volume_24h:
        return f"little trading (${r.get('volume_24h', 0):.0f}/day)"
    # research (Dec 3): busy markets fill us 3-10x more often, and their fill losses run 2-3x
    # their rewards; markets earning under 25% of their order cost a day lose the same way
    vmax = getattr(cfg, "max_volume_24h", 0)
    if vmax and r.get("volume_24h", 0) > vmax:
        return f"busy market (${r.get('volume_24h', 0):,.0f}/day traded, max ${vmax:,.0f})"
    roi_min = getattr(cfg, "min_day_roi", 0)
    cost = r.get("cost") or 0
    if roi_min and cost > 0 and r.get("est_day", 0) / cost < roi_min:
        return f"1d ROI {r.get('est_day', 0) / cost:.0%} under {roi_min:.0%}"
    return None


def age_hours(m: dict, now: float | None = None) -> float | None:
    """Hours since the market was created (rewards feed `created_at`), or None if unknown."""
    raw = (m.get("created_at") or m.get("createdAt") or "").strip()
    if not raw:
        return None
    try:
        d = dt.datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return round(((now or time.time()) - d.timestamp()) / 3600, 1)


def swing_check(r: dict, cfg, yes_token: str | None) -> str | None:
    """Swing pause (MAX_SWING_1H): why to skip a market whose price ranged more than that in the
    last hour, or None. Research (Dec 4, 7-day replay of 263 markets): fills after a 20c+ swing
    lost $1.93 each vs ~$0.75; pausing on a 1 h range over 20c came out best (+$90/week).
    The rewards feed shows a new market's day move as 0, so the day-move filter can't see them."""
    lim = getattr(cfg, "max_swing_1h", 0)
    if not lim or not yes_token:
        return None
    try:
        sw = pm.swing(pm.price_history(yes_token, time.time() - 3600))
    except Exception:
        return None                                   # no history: don't block on a blip
    r["swing"] = sw
    if sw > lim + 1e-9:
        return f"swing {sw * 100:.0f}c in 1h (max {lim * 100:.0f}c)"
    return None


def evaluate(m: dict, cfg) -> dict | None:
    """Read the book and estimate our $/day for a minimum-size quote within MAX_MARKET_USD."""
    toks = {t["outcome"].upper(): t["token_id"] for t in m["tokens"]}
    if "YES" not in toks:
        toks = {"YES": m["tokens"][0]["token_id"], "NO": m["tokens"][1]["token_id"]}
    try:
        book = Book.from_raw(pm.order_book(toks["YES"]))
    except Exception:
        return None
    if book.mid is None or book.best_ask - book.best_bid > cfg.scan_max_spread + 1e-9:
        return None
    rate = _rate(m)
    params = RewardParams(float(m["rewards_min_size"]), float(m["rewards_max_spread"]), rate)
    qs = QuoteSettings(max_market_usd=cfg.max_market_usd, max_buy_price=cfg.max_buy_price,
                       min_buy_price=getattr(cfg, "min_buy_price", 0.0), back_ticks=cfg.back_ticks)
    quotes = desired_quotes(book, params, 0.01, 0, 0, qs)
    if not quotes:
        return None
    cost = sum(q.price * q.size for q in quotes)
    # Cap the share: a share near 100% means nobody else is near the mid, which is exactly where the
    # estimate is least reliable and our order is the first one an informed trader hits.
    share = min(estimate_share(book, params, our_q(book, quotes, params)), cfg.scan_max_share)
    est = share * rate
    if est <= 0:
        return None
    end = _end(m)
    side_txt, side_why = sides_info(book, params, 0.01, 0, 0, qs, 5.0, quotes)
    mult = getattr(cfg, "exit_depth_mult", 0.0)
    _fit, depth_note = fit_exit_depth(quotes, book, mult, params.min_size)
    exit_ok = not mult or bool([q for q in _fit if q.side == "BUY"])
    return {"condition_id": m["condition_id"], "slug": m.get("market_slug", ""),
            "question": m.get("question", ""), "pool_day": round(rate, 2),
            "min_size": params.min_size, "max_spread": params.max_spread, "mid": round(book.mid, 4),
            "spread": round(book.best_ask - book.best_bid, 4), "sides": len(quotes),
            "sides_txt": side_txt, "sides_why": side_why,
            "exit_ok": exit_ok, "exit_note": depth_note,
            "cost": round(cost, 2), "share": round(share, 4), "est_day": round(est, 2),
            "min_cost": round(min_cost(m), 2), "depth": round(book_depth(book), 2),
            "end": end.strftime("%Y-%m-%d") if end else "", "volume_24h": round(float(m.get("volume_24hr") or 0)),
            "age_h": age_hours(m), "yes_token": toks["YES"]}


def scan(cfg, log=None, max_books: int = 250, exclude=()) -> dict:
    """Rank rewarded markets and pick the ones to quote. Returns the scanner.json payload."""
    t0 = time.time()
    now = dt.datetime.now(dt.timezone.utc)
    markets = pm.rewards_markets(pages=cfg.scan_pages)
    dropped: dict[str, int] = {}
    keep = []
    for m in markets:
        why = prefilter(m, cfg, now)
        if why:
            dropped[why] = dropped.get(why, 0) + 1
        else:
            keep.append(m)
    keep.sort(key=_rate, reverse=True)
    keep = keep[:max_books]
    # Good pools left out only because their minimum order costs more than one market's budget:
    # rank the biggest few as if the budget fit, to show what fewer, bigger markets would earn.
    big = []
    for m in markets:
        if prefilter(m, cfg, now) != TOO_BIG:
            continue
        mc = min_cost(m)
        if mc <= max(0.0, cfg.bankroll - cfg.reserve) and _prefilter_except_size(m, cfg, now) is None:
            big.append((m, mc))
    big.sort(key=lambda x: _rate(x[0]), reverse=True)
    big = big[:12]
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = [r for r in ex.map(lambda m: evaluate(m, cfg), keep) if r]
        too_big = [r for r in ex.map(lambda x: evaluate(x[0], _with_budget(cfg, x[1] * 1.02 + 0.01)), big)
                   if r]
    for r in too_big:
        r["skip"] = f"minimum ${r['min_cost']:.2f} > ${cfg.max_market_usd:g} per market"
        r["too_big"] = True
    too_big.sort(key=lambda r: r["est_day"], reverse=True)
    rows.sort(key=lambda r: r["est_day"], reverse=True)

    # Pick greedily by $/day within the bankroll, then confirm each with the CLOB (open, end date).
    budget = max(0.0, cfg.bankroll - cfg.reserve)
    picks = []
    for r in rows:
        if len(picks) >= cfg.max_markets:
            break
        why_thin = thin(r, cfg)
        if why_thin:
            r["skip"] = why_thin
            continue
        if r["condition_id"] in exclude:
            r["skip"] = "skipped by the bot a moment ago"
            continue
        if r["cost"] > budget + 1e-9:
            r["skip"] = "over the remaining budget"
            continue
        why_swing = swing_check(r, cfg, r.get("yes_token"))
        if why_swing:
            r["skip"] = why_swing
            continue
        try:
            info = pm.market_info(r["condition_id"])
        except Exception:
            r["skip"] = "couldn't load details"
            continue
        if not info.accepting_orders:
            r["skip"] = "not accepting orders"
            continue
        # The rewards list can lag a pool change; the market's own page is what the bot checks.
        if abs(info.daily_rate - r["pool_day"]) > 0.01:
            r["est_day"] = round(r["share"] * info.daily_rate, 2)
            r["pool_day"] = round(info.daily_rate, 2)
        if info.daily_rate < cfg.min_daily_rate:
            r["skip"] = f"pool now ${info.daily_rate:g}/day"
            continue
        if info.end_date_iso:
            end = dt.datetime.fromisoformat(info.end_date_iso.replace("Z", "+00:00"))
            if (end - now).total_seconds() < cfg.scan_min_days_to_end * 86400:
                r["skip"] = "ends too soon"
                continue
        r["picked"] = True
        picks.append(r)
        budget -= r["cost"]
    budgets = allocate(picks, max(0.0, cfg.bankroll - cfg.reserve),
                       getattr(cfg, "max_market_share", MAX_MARKET_SHARE) or 1.0)
    for r in picks:
        r["budget"] = budgets[r["condition_id"]]
    out = {"scanned_at": time.time(), "took_s": round(time.time() - t0, 1),
           "markets_seen": len(markets), "books_read": len(keep), "dropped": dropped,
           "budget": round(max(0.0, cfg.bankroll - cfg.reserve), 2),
           "per_market": round(cfg.max_market_usd, 2),
           "picks": [r["condition_id"] for r in picks], "budgets": budgets, "candidates": rows[:40],
           "too_big": too_big[:8]}
    if log is not None:
        log.event("scan", seen=len(markets), books=len(keep), took_s=out["took_s"],
                  picks=[f"{r['slug']} (${r['est_day']}/day, ${r['cost']})" for r in picks])
    return out


MAX_MARKET_SHARE = 0.40   # no market gets more than this share of the bankroll (one bad event)


def allocate(picks: list[dict], total: float, cap_share: float = MAX_MARKET_SHARE) -> dict:
    """Split the money over the picked markets by how much each earns per dollar of orders
    (est. $/day / order cost at the minimum size): each first gets what its minimum order costs,
    then the rest goes to the markets that pay most per dollar, in proportion, with no market above
    `cap_share` of the total (what a capped market can't take goes to the others). Our share of a
    pool is small (0.4-2.5% on Dec 3), so a bigger order earns about proportionally more there."""
    if not picks:
        return {}
    base = {r["condition_id"]: float(r["cost"]) for r in picks}
    w = {}
    for r in picks:
        cost = float(r.get("cost") or 0)
        w[r["condition_id"]] = max(float(r.get("est_day") or 0), 0.0) / cost if cost > 0 else 0.0
    if sum(w.values()) <= 0:
        w = {c: 1.0 for c in w}
    cap = {c: max(base[c], cap_share * total) for c in base}
    out = dict(base)
    extra = max(0.0, total - sum(base.values()))
    open_ = {c for c in base if out[c] < cap[c] - 1e-9 and w[c] > 0}
    while extra > 1e-6 and open_:
        tw = sum(w[c] for c in open_)
        spent = 0.0
        for c in list(open_):
            add = min(extra * w[c] / tw, cap[c] - out[c])
            out[c] += add
            spent += add
            if out[c] >= cap[c] - 1e-9:
                open_.discard(c)
        extra -= spent
        if spent <= 1e-9:
            break
    return {c: round(v, 2) for c, v in out.items()}


def save(state_dir: Path, result: dict):
    path = state_dir / "scanner.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=1))
    tmp.replace(path)
