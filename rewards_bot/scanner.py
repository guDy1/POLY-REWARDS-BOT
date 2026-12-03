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
  4. picks the best $/day markets until MAX_MARKETS or the bankroll (BANKROLL - RESERVE) is used up.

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
from .strategy import Book, QuoteSettings, RewardParams, desired_quotes, estimate_share, our_q

# Markets the research says to avoid: fast, news/tick-driven prices that pick off resting quotes.
AVOID = re.compile(
    r"temperature|weather|rain|snow|hurricane|"                       # weather
    r"up[- ]or[- ]down|price[- ]of[- ](bitcoin|btc|eth|sol|xrp)|"      # short-term crypto
    r"\bvs\.?\b|\bo/u\b|over/under|spread|moneyline|"                  # sports lines
    r"\b(nba|nfl|nhl|mlb|ncaa|ufc|atp|wta|epl|premier[- ]league|champions[- ]league)\b|"
    r"\b(win|beat|score)\b.*\b(on|tonight|game|match)\b|"
    # "... on December 7": one-day event markets jump to 0 or 1 during that day
    r"\bon[- ](jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(tember)?|"
    r"oct(ober)?|nov(ember)?|dec(ember)?)[- ]\d{1,2}\b",
    re.IGNORECASE)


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


def prefilter(m: dict, cfg, now: dt.datetime) -> str | None:
    """Reason to drop a market before reading its book, or None to keep it."""
    rate = _rate(m)
    if rate < cfg.min_daily_rate:
        return "pool too small"
    text = f"{m.get('question', '')} {m.get('market_slug', '')} {m.get('event_slug', '')}"
    if AVOID.search(text):
        return "weather / sports / short-term"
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
        return "minimum size too big for our budget"
    if abs(float(m.get("one_day_price_change") or 0)) > cfg.scan_max_day_move:
        return "moved too much in the last day"
    end = _end(m)
    if end is not None and end < now:
        end = None                                    # stale end date in the rewards feed; check later
    if end is not None and (end - now).total_seconds() < cfg.scan_min_days_to_end * 86400:
        return "ends too soon"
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
    quotes = desired_quotes(book, params, 0.01, 0, 0, QuoteSettings(max_market_usd=cfg.max_market_usd,
                                                                    max_buy_price=cfg.max_buy_price))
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
    return {"condition_id": m["condition_id"], "slug": m.get("market_slug", ""),
            "question": m.get("question", ""), "pool_day": round(rate, 2),
            "min_size": params.min_size, "max_spread": params.max_spread, "mid": round(book.mid, 4),
            "spread": round(book.best_ask - book.best_bid, 4), "sides": len(quotes),
            "cost": round(cost, 2), "share": round(share, 4), "est_day": round(est, 2),
            "end": end.strftime("%Y-%m-%d") if end else "", "volume_24h": round(float(m.get("volume_24hr") or 0))}


def scan(cfg, log=None, max_books: int = 250) -> dict:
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
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = [r for r in ex.map(lambda m: evaluate(m, cfg), keep) if r]
    rows.sort(key=lambda r: r["est_day"], reverse=True)

    # Pick greedily by $/day within the bankroll, then confirm each with the CLOB (open, end date).
    budget = max(0.0, cfg.bankroll - cfg.reserve)
    picks = []
    for r in rows:
        if len(picks) >= cfg.max_markets:
            break
        if r["cost"] > budget + 1e-9:
            r["skip"] = "over the remaining budget"
            continue
        try:
            info = pm.market_info(r["condition_id"])
        except Exception:
            r["skip"] = "couldn't load details"
            continue
        if not info.accepting_orders:
            r["skip"] = "not accepting orders"
            continue
        if info.end_date_iso:
            end = dt.datetime.fromisoformat(info.end_date_iso.replace("Z", "+00:00"))
            if (end - now).total_seconds() < cfg.scan_min_days_to_end * 86400:
                r["skip"] = "ends too soon"
                continue
        r["picked"] = True
        picks.append(r)
        budget -= r["cost"]
    out = {"scanned_at": time.time(), "took_s": round(time.time() - t0, 1),
           "markets_seen": len(markets), "books_read": len(keep), "dropped": dropped,
           "budget": round(max(0.0, cfg.bankroll - cfg.reserve), 2),
           "picks": [r["condition_id"] for r in picks], "candidates": rows[:40]}
    if log is not None:
        log.event("scan", seen=len(markets), books=len(keep), took_s=out["took_s"],
                  picks=[f"{r['slug']} (${r['est_day']}/day, ${r['cost']})" for r in picks])
    return out


def save(state_dir: Path, result: dict):
    path = state_dir / "scanner.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=1))
    tmp.replace(path)
