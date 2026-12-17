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
from .strategy import (Book, QuoteSettings, RewardParams, desired_quotes, estimate_share, our_q, sides_info,
                       fit_exit_depth, fill_loss_day, queue_ahead)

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
    # v1.64: box office (Dec 16: Hunger Games 5th-weekend YES bought 0.27, swung 0.15-0.65, sold 0.07, -$8.60)
    r"box[- ]office", r"weekend[- ]gross", r"opening[- ]weekend",
]
# Terms added to the built-in lists after release, by list: a saved list equal to the built-in one
# minus these is an untouched default and follows the new built-in list.
ADDED_TERMS = {"AVOID_TERMS": [r"box[- ]office", r"weekend[- ]gross", r"opening[- ]weekend"]}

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


# Research Dec 8 (fills deep-dive, section 6): with fill losses at the live level, a market's first 4 h lost
# 4x its rewards; a 12 h minimum age netted the most (+$564/week vs none; 24 h +$326, 48 h +$259).
TOO_NEW = "too new (under the minimum age)"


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
    min_age = getattr(cfg, "min_age_h", 0)
    if min_age:
        age = age_hours(m, now.timestamp())
        if age is not None and age < min_age:
            return TOO_NEW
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
    pump_lim = getattr(cfg, "pump_pct", 0)
    if (not lim and not pump_lim) or not yes_token:
        return None
    try:
        hist = pm.price_history(yes_token, time.time() - 3600)
    except Exception:
        return None                                   # no history: don't block on a blip
    sw = pm.swing(hist)
    r["swing"] = sw
    if lim and sw > lim + 1e-9:
        return f"swing {sw * 100:.0f}c in 1h (max {lim * 100:.0f}c)"
    if pump_lim:
        tok, rise = pm.pump(hist)
        if rise >= pump_lim - 1e-9:
            return f"{tok} pumped {rise:.0%} over its 1h low (max {pump_lim:.0%})"
    return None


# ---- Expected fill loss from the market's own recent trades (research Dec 8, fills deep-dive) ----
# Live (Dec 3-5) we were filled 7x more often than the replay assumed and fills ate all the rewards
# (rewards $0.097, fill losses $0.098 per market-hour). A market's taker sells in the first half of a
# week predicted its fill losses in the second half (correlation 0.64 over 143 markets); ranking by
# rewards minus that predicted loss turned the replay's top 8 from -$14/day to +$65/day.
# Calibration (live): every taker sell of 5+ shares cost us about 0.71c per share of our order.
LOSS_WINDOW_S = 72 * 3600     # trades read per candidate
LOSS_CACHE_S = 300            # re-read a market's trades at most this often (v1.52: was 30 min)
MIN_SELL_SHARES = 5.0
# v1.55: each candidate's trades kept between scans (by condition id); a scan reads only what is new
# since the newest one kept, so the score is always current (v1.52 kept a 5-minute-old answer).
_LOSS_CACHE: dict[str, dict] = {}
FEED = None        # the bot's stream.Feed: lets a scan skip markets the feed saw no trade in


def taker_sells(trades: list[dict], yes_token: str) -> dict:
    """Taker sells of 5+ shares per token ("YES" / "NO") in a list of data-api trades. A taker
    selling Yes, or buying No against a Yes bid, hits the Yes bid; the mirror for No."""
    out = {"YES": 0, "NO": 0}
    for t in trades:
        if float(t.get("size") or 0) < MIN_SELL_SHARES:
            continue
        is_yes = str(t.get("token_id", "")) == str(yes_token)
        sell = str(t.get("side", "")).upper() == "SELL"
        out["YES" if is_yes == sell else "NO"] += 1
    return out


def taker_sell_sizes(trades: list[dict], yes_token: str, since: float) -> dict:
    """v1.61: sizes of the taker sells that hit each token's bid ("YES" / "NO") at or after `since`
    (any size: the fill-risk rule compares each one with the queue in front of our bid)."""
    out = {"YES": [], "NO": []}
    for t in trades:
        if _ts(t) < since:
            continue
        is_yes = str(t.get("token_id", "")) == str(yes_token)
        sell = str(t.get("side", "")).upper() == "SELL"
        try:
            out["YES" if is_yes == sell else "NO"].append(float(t.get("size") or 0))
        except (TypeError, ValueError):
            pass
    return out


PRIOR_SELLS_DAY = 10.0        # a market with little history starts at this many taker sells/day per token
PRIOR_HOURS = 24.0            # ...weighted like this many hours of its own trades (live markets Dec 3-5 averaged
                              # 10.3 sells/day on the token we quoted; 8 of the 11 filled were under 30 h old)


def blend_rate(count: float, hours: float, prior: float = PRIOR_SELLS_DAY, prior_h: float = PRIOR_HOURS) -> float:
    """Sells per day from `count` sells seen over `hours` of history, pulled toward `prior` when the
    history is short: a new market isn't assumed safe just because it has had no time to trade."""
    hours = max(hours, 1.0)
    return (count + prior * prior_h / 24.0) / (hours + prior_h) * 24.0


def _ts(t: dict) -> float:
    try:
        return float(t.get("timestamp") or 0)
    except (TypeError, ValueError):
        return 0.0


def market_trades(condition_id: str, now: float, tokens=()) -> tuple[list, float]:
    """A market's trades over the last LOSS_WINDOW_S and the time they cover from. The first read
    takes up to 4 pages; after that only trades at or after the newest one kept are read (one small
    request, more pages only when there are more new trades) and those replace the kept ones from
    that second on, so nothing is counted twice or missed. With the feed following both tokens
    and no trade printed since the last read, nothing is read at all. A full re-read every
    LOSS_CACHE_S x 12 (1 h) guards against drift."""
    since = now - LOSS_WINDOW_S
    c = _LOSS_CACHE.get(condition_id)
    if c is None or now - c["full"] > LOSS_CACHE_S * 12:
        rows = pm.recent_trades(condition_id, since, max_pages=4)
        start = since
        if rows and len(rows) >= 2000:            # page cap reached: count from the oldest read
            start = min(_ts(t) for t in rows)
        c = {"rows": rows, "start": start, "read": now, "full": now}
        _LOSS_CACHE[condition_id] = c
        return rows, start
    if FEED is not None and tokens and FEED.quiet_since(tokens, c["read"]):
        c["read"] = now
        return c["rows"], c["start"]
    newest = max((_ts(t) for t in c["rows"]), default=since)
    fresh = pm.recent_trades(condition_id, newest, max_pages=4)
    old = [t for t in c["rows"] if since <= _ts(t) < newest] if any(_ts(t) for t in c["rows"]) \
        else []
    c["rows"] = old + [t for t in fresh if _ts(t) >= newest]
    c["read"] = now
    c["start"] = max(c["start"], since)
    return c["rows"], c["start"]


def sells_per_day(condition_id: str, yes_token: str, age_h: float | None, now: float | None = None,
                  tokens=()) -> dict:
    """Taker sells per day per token over the last 72 h, or the market's life when it is younger
    (blended with PRIOR_SELLS_DAY, see blend_rate). Also returns "hours": the history behind it."""
    now = now or time.time()
    trades, start = market_trades(condition_id, now, tokens=tokens)
    span = min(LOSS_WINDOW_S, max(now - start, 3600))
    if age_h is not None:
        span = min(span, max(age_h * 3600, 3600))
    hours = span / 3600
    n = taker_sells(trades, yes_token)
    out = {k: blend_rate(v, hours) for k, v in n.items()}
    out["hours"] = round(hours, 1)
    return out


def expected_loss(r: dict, sells: dict, fill_ratio: float, loss_per_share: float) -> float:
    """$/day our buy orders in a candidate are expected to lose to fills."""
    return sum(sells.get(tok, 0.0) * fill_ratio * size * loss_per_share for tok, _px, size in r.get("buys") or [])


def score_by_loss(rows: list[dict], cfg, haircut: float = 0.8, workers: int = 8) -> None:
    """Add sells_day / exp_loss_day / score_day (haircut x est. $/day - expected loss) to the rows
    that pass the filters. A row whose trades can't be read keeps no score (ranked by est. $/day)."""
    fr = getattr(cfg, "fill_ratio", 0.25)
    lps = getattr(cfg, "loss_per_share", 0.03)

    def one(r):
        try:
            s = sells_per_day(r["condition_id"], r["yes_token"], r.get("age_h"),
                              tokens=[t for t in (r["yes_token"], r.get("no_token")) if t])
        except Exception:
            return
        toks = {b[0] for b in r.get("buys") or []}
        r["sells_day"] = round(sum(s.get(t, 0.0) for t in toks), 1)
        r["sells_hours"] = s.get("hours")
        loss = expected_loss(r, s, fr, lps)
        if getattr(cfg, "fill_risk", False) and r.get("q_ahead"):
            # v1.61: a burst of big sells in the last hour weighs more than the 72 h average
            win = getattr(cfg, "fill_risk_window_s", 3600.0)
            c = _LOSS_CACHE.get(r["condition_id"]) or {}
            sizes = taker_sell_sizes(c.get("rows") or [], r["yes_token"], time.time() - win)
            burst = sum(fill_loss_day(sizes.get(tok, []), qa, size, win, lps)
                        for (tok, _px, size), qa in zip(r.get("buys") or [], r["q_ahead"]))
            r["burst_loss_day"] = round(burst, 2)
            loss = max(loss, burst)
        r["exp_loss_day"] = round(loss, 2)
        r["score_day"] = round(haircut * r["est_day"] - r["exp_loss_day"], 2)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, rows))


def yes_no(m: dict) -> dict:
    toks = {t["outcome"].upper(): t["token_id"] for t in m["tokens"]}
    if "YES" not in toks:
        toks = {"YES": m["tokens"][0]["token_id"], "NO": m["tokens"][1]["token_id"]}
    return toks


BOOK_CHUNK = 50      # books per POST /books request


def read_books(tokens: list[str], feed=None, workers: int = 8) -> tuple[dict, dict]:
    """v1.55: the books of many tokens, fast: from the feed when it follows the token, the rest
    with POST /books, 50 per request, in parallel (Dec 9: 470 books in 0.3 s instead of 8.4 s with
    470 single reads). A book a batch did not return is read on its own, as before. Returns
    (books by token, counts by source)."""
    out: dict[str, dict] = {}
    n = {"feed": 0, "batch": 0, "single": 0}
    if feed is not None:
        for t in tokens:
            raw = feed.book_raw(t)
            if raw is not None:
                out[t] = raw
                n["feed"] += 1
    need = [t for t in dict.fromkeys(tokens) if t not in out]

    def chunk(part):
        try:
            got = pm.order_books(part) or {}
        except Exception:
            got = {}
        res = {t: got[t] for t in part if t in got}
        k = len(res)
        for t in part:
            if t not in res:
                try:
                    res[t] = pm.order_book(t)
                except Exception:
                    pass
        return res, k
    parts = [need[i:i + BOOK_CHUNK] for i in range(0, len(need), BOOK_CHUNK)]
    if parts:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for res, k in ex.map(chunk, parts):
                out.update(res)
                n["batch"] += k
                n["single"] += len(res) - k
    return out, n


def evaluate(m: dict, cfg, raw: dict | None = None) -> dict | None:
    """Estimate our $/day for a minimum-size quote within MAX_MARKET_USD from the market's book
    (`raw`, read by read_books; read here when not given)."""
    toks = yes_no(m)
    try:
        book = Book.from_raw(raw if raw is not None else pm.order_book(toks["YES"]))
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
            "age_h": age_hours(m), "yes_token": toks["YES"], "no_token": toks.get("NO"),
            "buys": [[q.token, q.price, q.size] for q in quotes if q.side == "BUY"],
            "q_ahead": [round(queue_ahead(book, q.token, q.price, 0.01), 1) for q in quotes if q.side == "BUY"]}


SLOT_BOOKS = 30   # bigger-minimum markets read per scan for empty slots (highest pools first)


def pick(rows: list[dict], picks: list[dict], budget: float, cfg, now, exclude=()) -> float:
    """Pick greedily (rows already ranked) within the budget, confirming each with the CLOB (open,
    pool, end date). Appends to `picks`, marks the others with a skip reason; returns what is left."""
    use_loss = getattr(cfg, "score_by_loss", False)
    for r in rows:
        if len(picks) >= cfg.max_markets:
            break
        why_thin = thin(r, cfg)
        if why_thin:
            r["skip"] = why_thin
            continue
        if use_loss and r.get("score_day") is not None and r["score_day"] <= 0:
            r["skip"] = (f"fill losses > rewards (~${r['exp_loss_day']:.2f}/day lost on "
                         f"{r['sells_day']:g} sells/day)")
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
    return budget


STICKY = 1.25   # a market being quoted stays picked unless a new one scores this much more (or it fails a filter)


def _sticky_sort(rows: list[dict], keep, key, hold=()):
    """Rank rows by `key`, with the markets in `keep` (quoted now) counted STICKY x better, so a
    rescan doesn't swap markets (and cancel their orders) on small changes of the estimate.
    v1.56: markets in `hold` (picked less than PICK_HOLD_MIN ago) come first: the estimate of a
    market moves 2x between scans (Dec 9: 1.90-5.14 $/day for the same market within 5 minutes),
    more than STICKY, so slots 3-4 swapped on almost every 30 s scan."""
    def k(r):
        v = key(r)
        held = r["condition_id"] in hold
        return (held, v * STICKY if r["condition_id"] in keep and v > 0 else v)
    rows.sort(key=k, reverse=True)


def without_ours(raw: dict, own) -> dict:
    """v1.56: the YES book without our own resting orders, so the scanner doesn't count us as our
    own competition. The YES book mirrors the NO book (a NO bid at p is a YES ask at 1 - p), so our
    NO orders are taken off the other side. `own`: dicts with token, side, price, size, filled."""
    if not own or not raw:
        return raw
    bids = {round(float(l["price"]), 4): float(l["size"]) for l in raw.get("bids") or []}
    asks = {round(float(l["price"]), 4): float(l["size"]) for l in raw.get("asks") or []}
    for o in own:
        try:
            p, left = float(o["price"]), float(o.get("size", 0)) - float(o.get("filled", 0) or 0)
        except (KeyError, TypeError, ValueError):
            continue
        yes, buy = str(o.get("token")).upper() == "YES", str(o.get("side")).upper() == "BUY"
        side, px = (bids if buy else asks, p) if yes else (asks if buy else bids, 1 - p)
        k = round(px, 4)
        if k in side:
            side[k] = max(0.0, side[k] - left)
    return dict(raw, bids=[{"price": str(p), "size": str(z)} for p, z in sorted(bids.items()) if z > 1e-9],
                asks=[{"price": str(p), "size": str(z)} for p, z in sorted(asks.items(), reverse=True) if z > 1e-9])


WATCH = 50       # v1.55: candidates whose books and trades the bot follows on the market feed


def scan(cfg, log=None, max_books: int = 500, exclude=(), quoting=(), feed=None, hold=(), own=None) -> dict:
    """Rank rewarded markets and pick the ones to quote. Returns the scanner.json payload."""
    t0 = time.time()
    now = dt.datetime.now(dt.timezone.utc)
    markets = pm.rewards_markets(pages=cfg.scan_pages, min_rate=cfg.min_daily_rate)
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
    # Good pools left out only because their minimum order costs more than one market's budget.
    # v1.50: when fewer than MAX_MARKETS pass, these can fill the empty slots if their minimum order
    # fits MAX_MARKET_SHARE (40%) of the bank (Dec 9: at $25 / 4 markets, 489 of 1,000 rewarded
    # markets were dropped as "minimum too big" and 0-1 market passed; the rest sat idle).
    total = max(0.0, cfg.bankroll - cfg.reserve)
    share_cap = getattr(cfg, "max_market_share", MAX_MARKET_SHARE) or 1.0
    wide = max(cfg.max_market_usd, share_cap * total)
    big = []
    for m in markets:
        if prefilter(m, cfg, now) != TOO_BIG:
            continue
        mc = min_cost(m)
        if mc <= total and _prefilter_except_size(m, cfg, now) is None:
            big.append((m, mc))
    big.sort(key=lambda x: _rate(x[0]), reverse=True)
    big = [x for x in big if x[1] <= wide][:SLOT_BOOKS] + [x for x in big if x[1] > wide][:12]
    books, src = read_books([yes_no(m)["YES"] for m in keep] + [yes_no(x[0])["YES"] for x in big], feed)
    own = own or {}

    def bk(m):
        return without_ours(books.get(yes_no(m)["YES"], {}), own.get(m["condition_id"]))
    rows = [r for r in (evaluate(m, cfg, bk(m)) for m in keep) if r]
    too_big = [r for r in (evaluate(x[0], _with_budget(cfg, x[1] * 1.02 + 0.01), bk(x[0])) for x in big) if r]
    for r in too_big:
        r["skip"] = f"minimum ${r['min_cost']:.2f} > ${cfg.max_market_usd:g} per market"
        r["too_big"] = True
    too_big.sort(key=lambda r: r["est_day"], reverse=True)
    rows.sort(key=lambda r: r["est_day"], reverse=True)
    use_loss = getattr(cfg, "score_by_loss", False)
    if use_loss:
        # Only candidates that pass the filters (at most 40, best est. first) get their trades read.
        ok = [r for r in rows if r["condition_id"] not in exclude and thin(r, cfg) is None][:40]
        score_by_loss(ok, cfg)
    _sticky_sort(rows, quoting, (lambda r: r.get("score_day", r["est_day"])) if use_loss else (lambda r: r["est_day"]),
                 hold)

    budget = total
    picks = []
    budget = pick(rows, picks, budget, cfg, now, exclude)
    if len(picks) < cfg.max_markets:
        # Empty slots: bigger-minimum markets, each at most 40% of the bank and what is left.
        slot = [r for r in too_big if r["cost"] <= min(wide, budget) + 1e-9]
        if use_loss:
            score_by_loss([r for r in slot if r["condition_id"] not in exclude and thin(r, cfg) is None][:20], cfg)
        _sticky_sort(slot, quoting, (lambda r: r.get("score_day", r["est_day"])) if use_loss else (lambda r: r["est_day"]),
                     hold)
        for r in slot:
            r["skip"] = f"minimum ${r['min_cost']:.2f}: only for an empty slot"
        before = len(picks)
        pick(slot, picks, budget, cfg, now, exclude)
        for r in picks[before:]:
            r["slot_fill"] = True
            r.pop("skip", None)
    budgets = allocate(picks, total, share_cap)
    for r in picks:
        r["budget"] = budgets[r["condition_id"]]
    out = {"scanned_at": time.time(), "took_s": round(time.time() - t0, 1),
           "markets_seen": len(markets), "books_read": len(keep), "dropped": dropped,
           "books_from": src,
           "watch": [t for r in (rows + too_big)[:WATCH] for t in (r["yes_token"], r.get("no_token")) if t],
           "budget": round(max(0.0, cfg.bankroll - cfg.reserve), 2),
           "per_market": round(cfg.max_market_usd, 2),
           "picks": [r["condition_id"] for r in picks], "budgets": budgets,
           "slot_fills": [r["condition_id"] for r in picks if r.get("slot_fill")], "candidates": rows[:40],
           "too_big": [r for r in too_big if r.get("picked")]
                      + [r for r in too_big if not r.get("picked")][:8]}
    if log is not None and set(out["picks"]) != set(quoting):     # every minute: log only changes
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
