"""Trade history: every buy matched with what closed it (a sale, a merge, or the market resolving),
with its P&L. Live data comes from Polymarket's own record of the wallet (data API, no keys), so
trades made by hand or while the bot was off count too.

Standard library only: the control panel imports this without the bot's packages.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

DATA = "https://data-api.polymarket.com"
EPS = 1e-6

# How a sale was made, from the bot's own events around the same time
SALE_EVENTS = {"hedge_sell": "hedge (market sell)", "kill_sell": "kill switch",
               "position_stop_sell": "position stop", "manual_close": "closed by hand (panel)",
               "exit_sell": "sold at entry + 1c (under 5 shares)"}


def _get(path: str, params: dict) -> dict | list:
    url = f"{DATA}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "poly-rewards-bot-panel",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def _rows(d) -> list:
    return d.get("data", []) if isinstance(d, dict) else (d or [])


def fetch_activity(address: str, pages: int = 10, since: float | None = None) -> list[dict]:
    """The wallet's trades, merges and redemptions, oldest first. With since (epoch), stops paging
    once a page reaches back past it."""
    out, cursor = [], None
    for _ in range(pages):
        params = {"user": address, "limit": 500}
        if cursor:
            params["cursor"] = cursor
        d = _get("/v2/activity", params)
        rows = _rows(d)
        out += rows
        pg = (d.get("pagination") if isinstance(d, dict) else None) or {}
        cursor = pg.get("next_cursor")
        if not rows or not pg.get("has_more") or not cursor:
            break
        if since is not None and min(float(r.get("timestamp") or 0) for r in rows) < since:
            break
    return sorted(out, key=lambda r: r.get("timestamp", 0))


def fetch_reward_payouts(address: str) -> list[dict]:
    """Reward payouts Polymarket sent to the wallet (REWARD rows of its activity), newest first."""
    return _rows(_get("/v2/activity", {"user": address, "type": "REWARD", "limit": 100}))


CASH_IN = {"REWARD", "REDEEM", "MERGE", "MAKER_REBATE", "REBATE", "CONVERSION"}
CASH_OUT = {"SPLIT"}


def cash_flow_points(activity: list[dict]) -> list[tuple[float, float]]:
    """(time, signed USDC) of every cash move the wallet's own Polymarket activity made: sales,
    rewards, redemptions and merges in (+), buys and splits out (-)."""
    out = []
    for r in activity or []:
        usdc = _f(r.get("usdc_size", r.get("usdcSize")))
        kind = str(r.get("type") or "").upper()
        if kind == "TRADE":
            side = str(r.get("side") or "").upper()
            v = usdc if side == "SELL" else -usdc if side == "BUY" else 0.0
        elif kind in CASH_IN:
            v = usdc
        elif kind in CASH_OUT:
            v = -usdc
        else:
            continue
        out.append((_f(r.get("timestamp")), v))
    return out


def cash_flows(activity: list[dict], t0: float, t1: float) -> float:
    """Cash the wallet's own Polymarket activity moved in (t0, t1]. What the cash did beyond this
    was a deposit or a withdrawal."""
    return sum(v for ts, v in cash_flow_points(activity) if t0 < ts <= t1)


def fetch_positions(address: str) -> list[dict]:
    return _rows(_get("/v2/positions", {"user": address, "limit": 500}))


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def wallet_trades(activity: list[dict]) -> list[dict]:
    """Polymarket activity rows -> {ts, slug, token, token_id, cid, kind, side, size, price, usdc}."""
    out = []
    for r in activity:
        kind = str(r.get("type", "")).upper()
        if kind not in ("TRADE", "REDEEM", "MERGE"):
            continue
        out.append({"ts": int(_f(r.get("timestamp"))), "slug": r.get("slug") or "",
                    "token": str(r.get("outcome") or "").upper(), "token_id": str(r.get("token_id") or ""),
                    "cid": r.get("condition_id") or "", "kind": kind.lower(),
                    "side": str(r.get("side") or "").upper(), "size": _f(r.get("size")),
                    "price": _f(r.get("price")), "usdc": _f(r.get("usdc_size"))})
    return out


def sale_label(trade: dict, events: list[dict] | None) -> str:
    """How a sale was made: the bot's hedge / kill switch / position stop, its own resting sell,
    or outside the bot (by hand, or while the bot was off)."""
    for e in events or []:
        if e.get("market") != trade["slug"]:
            continue
        ep = _f(e.get("_epoch"))
        if abs(ep - trade["ts"]) > 120:
            continue
        ev = e.get("event")
        if ev in SALE_EVENTS:
            return SALE_EVENTS[ev]
        if ev == "fill" and str(e.get("side", "")).upper() == "SELL":
            return "bot sale (resting sell)"
    return "outside the bot"


def round_trips(trades: list[dict], positions: list[dict] | None = None,
                events: list[dict] | None = None, now: float | None = None):
    """Match buys with what closed them, first in first out per token.

    Returns (closed, open): closed rows {opened, closed, slug, token, size, buy, sell, how, pnl};
    open rows {opened, slug, token, size, buy, now_price, value, pnl}. A position Polymarket shows
    as resolved but not yet redeemed is closed at its final price ("resolved, not redeemed")."""
    now = now or time.time()
    lots: dict[str, list[dict]] = {}          # token_id -> [{ts, size, price, slug, token, cid}]
    closed: list[dict] = []

    def close(tid: str, size: float, price: float, ts: int, how: str):
        q = lots.get(tid) or []
        left = size
        taken, cost, first = 0.0, 0.0, None
        while left > EPS and q:
            lot = q[0]
            n = min(lot["size"], left)
            first = lot["ts"] if first is None else first
            taken += n
            cost += n * lot["price"]
            lot["size"] -= n
            left -= n
            if lot["size"] <= EPS:
                q.pop(0)
        if taken <= EPS:
            return None
        info = last_lot.get(tid, {})
        row = {"opened": first, "closed": ts, "slug": info.get("slug", ""), "token": info.get("token", ""),
               "size": round(taken, 4), "buy": round(cost / taken, 4), "sell": round(price, 4),
               "how": how, "pnl": round(taken * price - cost, 4)}
        closed.append(row)
        return row

    last_lot: dict[str, dict] = {}
    for t in sorted(trades, key=lambda x: x["ts"]):
        if t["kind"] == "trade" and t["side"] == "BUY" and t["size"] > EPS:
            lot = {"ts": t["ts"], "size": t["size"], "price": t["price"], "slug": t["slug"],
                   "token": t["token"], "cid": t["cid"]}
            lots.setdefault(t["token_id"], []).append(lot)
            last_lot[t["token_id"]] = dict(lot)
        elif t["kind"] == "trade" and t["side"] == "SELL":
            close(t["token_id"], t["size"], t["price"], t["ts"], sale_label(t, events))
        elif t["kind"] in ("merge", "redeem"):
            tids = [tid for tid, q in lots.items() if q and q[0]["cid"] == t["cid"]]
            held = {tid: sum(l["size"] for l in lots[tid]) for tid in tids}
            if not held:
                continue
            if t["kind"] == "merge":
                # A Yes+No pair pays $1: split it so each side closes at its cost plus half the spread.
                pairs = min([t["size"]] + list(held.values())) if len(held) == 2 else 0.0
                if pairs <= EPS:
                    continue
                avg = {tid: sum(l["size"] * l["price"] for l in lots[tid]) / held[tid] for tid in held}
                extra = (1.0 - sum(avg.values())) / 2
                for tid in held:
                    close(tid, pairs, avg[tid] + extra, t["ts"], "merged Yes+No")
            else:
                total = sum(held.values())
                for tid, n in held.items():
                    # the winning side pays $1 a share: whichever side's shares match the payout
                    price = 1.0 if abs(n - t["usdc"]) < 0.02 * max(n, 1) else (
                        0.0 if len(held) > 1 else min(1.0, t["usdc"] / n if n else 0.0))
                    if len(held) > 1 and abs(total - t["usdc"]) < 0.02 * total:
                        price = t["usdc"] / total
                    close(tid, n, price, t["ts"], "resolved (redeemed)")

    pos_by_tid = {str(p.get("token_id")): p for p in positions or []}
    open_rows = []
    for tid, q in lots.items():
        n = sum(l["size"] for l in q)
        if n <= 0.01:
            continue
        p = pos_by_tid.get(tid)
        if positions is not None and p is None:
            # Polymarket no longer shows it: sold or redeemed in a way the activity list missed.
            continue
        price = _f(p.get("current_price"), None) if p else None
        if p and p.get("redeemable"):
            # closed when the market resolved (Polymarket's last event on it), not "now": the
            # row's date and hold time must not move every time the history reloads
            when = int(_f(p.get("last_event_at"), 0) or now)
            close(tid, n, price if price is not None else 0.0, when, "resolved, not redeemed")
            continue
        cost = sum(l["size"] * l["price"] for l in q)
        open_rows.append({"opened": q[0]["ts"], "slug": q[0]["slug"], "token": q[0]["token"],
                          "size": round(n, 4), "buy": round(cost / n, 4),
                          "now_price": price, "value": round(n * price, 4) if price is not None else None,
                          "pnl": round(n * price - cost, 4) if price is not None else None})
    closed.sort(key=lambda r: r["closed"], reverse=True)
    open_rows.sort(key=lambda r: r["opened"], reverse=True)
    return closed, open_rows


def fill_status(slug: str, token: str, ts: float, closed: list[dict], open_rows: list[dict]) -> str:
    """What became of a buy fill: still held, or closed (how, at what price, P&L)."""
    token = str(token).upper()
    for r in open_rows:
        if r["slug"] == slug and r["token"] == token and r["opened"] <= ts + 120:
            return "still held"
    best = None
    for r in closed:
        if r["slug"] == slug and r["token"] == token and r["closed"] >= ts - 120:
            if best is None or r["closed"] < best["closed"]:
                best = r
    if best is None:
        return ""
    sign = "+" if best["pnl"] >= 0 else "-"
    return f"closed @ {best['sell']:g} ({best['how']}): {sign}${abs(best['pnl']):.2f}"


def reward_windows(quotes: list[dict], closed: list[dict], open_rows: list[dict],
                   now: float | None = None, max_gap: float = 120.0) -> None:
    """Estimated rewards per trade, from the bot's quote events ({market, _epoch, est_reward_day}):
    what quoting that market earned (the bot's estimate, $/day over the time between quotes,
    gaps over `max_gap` not counted) from the previous trade's close there up to this trade's
    close (open rows: up to now). Adds "est_rewards" to each row."""
    now = now or time.time()
    by_slug: dict[str, list] = {}
    for q in quotes:
        rate = q.get("est_reward_day")
        if isinstance(rate, (int, float)) and q.get("market"):
            by_slug.setdefault(q["market"], []).append((_f(q.get("_epoch")), float(rate)))
    cum: dict[str, list] = {}
    for slug, pts in by_slug.items():
        pts.sort()
        acc, out = 0.0, [(pts[0][0], 0.0)]
        for (t0, r0), (t1, _) in zip(pts, pts[1:]):
            if 0 < t1 - t0 <= max_gap:
                acc += r0 * (t1 - t0) / 86400
            out.append((t1, acc))
        cum[slug] = out

    def upto(slug, t):
        pts = cum.get(slug)
        if not pts or t < pts[0][0]:
            return 0.0
        lo, hi = 0, len(pts) - 1
        while lo < hi:                       # last point at or before t
            mid = (lo + hi + 1) // 2
            if pts[mid][0] <= t:
                lo = mid
            else:
                hi = mid - 1
        return pts[lo][1]

    rows = [(r["closed"] or now, r) for r in closed] + [(now, r) for r in open_rows]
    last: dict[str, float] = {}
    for t, r in sorted(rows, key=lambda x: x[0]):
        slug = r.get("slug", "")
        start = last.get(slug, float("-inf"))
        r["est_rewards"] = round(max(0.0, upto(slug, t) - (upto(slug, start) if start > float("-inf") else 0.0)), 4)
        last[slug] = t
